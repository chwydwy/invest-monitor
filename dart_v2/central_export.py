"""DART-010A: offline export of disclosure v2 records in the common data contract v1.0 envelope.

Reads only the frozen fixtures in dart_v2/fixtures and writes JSONL files plus a manifest into the
directory it is given. It never reads or writes the Pi5 queue, budget, outbox, D1, Telegram or any central
database, and it imports none of the v1 sending code (see test_central_export, C3).

Envelope: {contract_version "1.0", record_type, producer, producer_record_id, revision, payload}.
Identity is (producer, record_type, producer_record_id, revision): the same key with the same content is
a no-op, the same key with different content is an error. A re-analysis is a new revision of the analysis
record, never a correction of the document.

Not exported: disclosure text, summary text (off by default; summary transfer scope is still to be
confirmed with the central owner), prompt text, keys, headers, local paths, personal data. Publication
time is not invented: `published_at_utc` is null and `published_precision` is "date" (the receipt date).
DART corp codes are not mapped here: `corp_code` null, `corp_code_status` "unmapped".
"""
import hashlib
import json
import re
from pathlib import Path

from . import correction_link as cl
from . import decision_compare as dc
from . import grade_engine as ge
from . import grade_replay as gr
from .disclosure_type import split_title
from .earnings import classify as classify_earnings, load_targets
from .gemini_contract import DECISION, FLASH
from .number_trace import trace
from .replay import read_rss
from .summary_eval import PROMPT_VERSION as SUMMARY_PROMPT_VERSION

CONTRACT_VERSION = '1.0'
SUPPORTED_MAJOR = '1'
PRODUCER = 'invest-monitor/disclosure-v2'
FIXTURES = Path(__file__).with_name('fixtures')
RECORD_TYPES = ('disclosure_document', 'disclosure_relation', 'disclosure_analysis', 'earnings_queue_item')
ENVELOPE_KEYS = ('contract_version', 'record_type', 'producer', 'producer_record_id', 'revision', 'payload')
REQUIRED = {
    'disclosure_document': ('receipt_no', 'corp_code', 'corp_code_status', 'company_name', 'title', 'kind',
                            'receipt_date_kst', 'published_at_utc', 'published_precision', 'collected_at_utc',
                            'read_at_utc', 'evidence'),
    'disclosure_relation': ('correction_document_id', 'status', 'corrects_document_id', 'prior_revisions',
                            'reason_text', 'evidence', 'checks'),
    'disclosure_analysis': ('document_ref', 'summary_sha256', 'summary_text', 'summary_transfer', 'verified_numbers',
                            'flags', 'final_grade', 'model_grade', 'reasons', 'v1_compat', 'confidence',
                            'probabilities', 'models', 'prompt_versions', 'criteria_sha256', 'rules_sha256',
                            'policy_sha256', 'policy_version', 'engine_version', 'analyzed_at_utc', 'needs_review'),
    'earnings_queue_item': ('receipt_no', 'queue_state', 'correction_kind', 'disclosure_type', 'statement_basis',
                            'company_name', 'corp_code', 'corp_code_status', 'document_ref'),
}
ID_PATTERN = {
    'disclosure_document': re.compile(r'^\d{14}$'),
    'disclosure_relation': re.compile(r'^\d{14}:corrects$'),
    'disclosure_analysis': re.compile(r'^\d{14}:analysis$'),
    'earnings_queue_item': re.compile(r'^\d{14}$'),
}
FINAL_GRADES = ('critical', 'normal', 'exclude', 'review')
V1_COMPAT = {'critical': 'high', 'normal': 'normal', 'exclude': 'NO_SEND', 'review': None}
UTC_TEXT = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$')
LOCAL_PATH = re.compile(r'(?<![A-Za-z])[A-Za-z]:[\\/]|\\\\|/home/|/Users/|AppData', re.I)
SUMMARY_PENDING = 'pending_central_confirmation'
RELATIONS = FIXTURES / 'dart009b_relations.json'
RELATIONS_SHA256 = 'eb889ed7470c7b2793dbe2ef2ec6b45cb549b776348d63ab026a9a6908e077a0'
EARNINGS_RSS = (FIXTURES / 'sample_rss.xml', FIXTURES / 'earnings_rss_b.xml')
EARNINGS_TARGETS = FIXTURES / 'earnings_targets.json'
INPUT_FILES = ('dart005_cases.json', 'dart006_inputs.json', 'dart006_summaries.json', 'dart006b_summaries.json',
               'dart007_inputs.json', 'dart007_summaries.json', 'dart007_criteria.json', 'dart007_type_rules.json',
               'dart008_007c_answers.json', 'dart008_engine_policy.json', 'dart009b_relations.json',
               'sample_rss.xml', 'earnings_rss_b.xml', 'earnings_targets.json')


class ContractError(ValueError):
    """A record that breaks the contract. `code`: version, missing, format, conflict."""

    def __init__(self, code, message):
        super().__init__(f'{code}: {message}')
        self.code = code


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def utc_from_kst(text):
    return None if not text else gr.utc(text)


def envelope(record_type, producer_record_id, payload, revision=1):
    return {'contract_version': CONTRACT_VERSION, 'record_type': record_type, 'producer': PRODUCER,
            'producer_record_id': producer_record_id, 'revision': revision, 'payload': payload}


def _walk(value, path='payload'):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _walk(v, f'{path}.{k}')
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _walk(v, f'{path}[{i}]')
    else:
        yield path, value


def validate_record(record):
    """Return the record unchanged or raise ContractError (C6, C7)."""
    if not isinstance(record, dict):
        raise ContractError('format', 'record is not an object')
    missing = [k for k in ENVELOPE_KEYS if k not in record]
    if missing:
        raise ContractError('missing', f'envelope lacks {missing}')
    version = record['contract_version']
    if not isinstance(version, str) or not re.fullmatch(r'\d+\.\d+', version):
        raise ContractError('format', f'bad contract_version {version!r}')
    if version.split('.')[0] != SUPPORTED_MAJOR:
        raise ContractError('version', f'unsupported major version {version}')
    rtype = record['record_type']
    if rtype not in RECORD_TYPES:
        raise ContractError('format', f'unknown record_type {rtype!r}')
    if record['producer'] != PRODUCER:
        raise ContractError('format', 'unexpected producer')
    if not isinstance(record['producer_record_id'], str) or not ID_PATTERN[rtype].match(record['producer_record_id']):
        raise ContractError('format', f'bad producer_record_id for {rtype}')
    if type(record['revision']) is not int or record['revision'] < 1:
        raise ContractError('format', 'revision must be a positive integer')
    payload = record['payload']
    if not isinstance(payload, dict):
        raise ContractError('format', 'payload is not an object')
    missing = [k for k in REQUIRED[rtype] if k not in payload]
    if missing:
        raise ContractError('missing', f'{rtype} payload lacks {missing}')
    for path, value in _walk(payload):
        if isinstance(value, float):
            raise ContractError('format', f'{path} is a float; numbers travel as decimal strings')
        if isinstance(value, str):
            if path.split('.')[-1].endswith('_utc') and not UTC_TEXT.match(value):
                raise ContractError('format', f'{path} is not a UTC ...Z time')
            if LOCAL_PATH.search(value):
                raise ContractError('format', f'{path} carries a local path')
    if rtype == 'disclosure_analysis':
        if payload['final_grade'] not in FINAL_GRADES:
            raise ContractError('format', 'bad final_grade')
        if payload['v1_compat'] != V1_COMPAT[payload['final_grade']]:
            raise ContractError('format', 'v1_compat does not follow final_grade')
    if rtype == 'disclosure_relation' and payload['status'] != 'confirmed':
        raise ContractError('format', 'only confirmed relations are exported; holds stay internal')
    return record


class RecordLedger:
    """Idempotency by (producer, record_type, producer_record_id, revision) (C4)."""

    def __init__(self):
        self.records = {}

    @staticmethod
    def key(record):
        return (record['producer'], record['record_type'], record['producer_record_id'], record['revision'])

    def add(self, record):
        validate_record(record)
        key = self.key(record)
        if key in self.records:
            if canonical(self.records[key]) == canonical(record):
                return 'unchanged'
            raise ContractError('conflict', f'{key} already holds different content')
        self.records[key] = record
        return 'added'

    def sorted_records(self):
        return [self.records[k] for k in sorted(self.records, key=lambda k: (k[1], k[2], k[3]))]


# ---- inputs -----------------------------------------------------------------------------------------------

def _document_kind(title):
    _, markers, correction = split_title(title)
    if any('첨부' in m for m in markers):
        return 'attached_correction'
    return 'correction' if correction else 'original'


def _receipt_date(receipt):
    return f'{receipt[:4]}-{receipt[4:6]}-{receipt[6:8]}'


def load_relations():
    raw = RELATIONS.read_bytes()
    if sha256_bytes(raw) != RELATIONS_SHA256:
        raise ValueError('dart009b_relations.json differs from the frozen file')
    return json.loads(raw.decode('utf-8'))['cases']


def load_inputs():
    """Everything the export needs, from the frozen fixtures only (no network, no database)."""
    items = gr.engine_inputs()
    policy = gr.load_policy()
    cases = {**dc.new_cases(), **dc.old_cases()}
    rss_rows = [row for path in EARNINGS_RSS for row in read_rss(path)]
    return {
        'engine_items': items, 'policy': policy, 'cases': cases, 'relations': load_relations(),
        'earnings_rows': rss_rows, 'earnings_targets': load_targets(EARNINGS_TARGETS),
        'input_sha256': {name: sha256_bytes((FIXTURES / name).read_bytes()) for name in INPUT_FILES},
    }


# ---- records ----------------------------------------------------------------------------------------------

def _evidence_from_case(case):
    if case.get('sources'):
        return [{'url': s['url'], 'part': s.get('part'), 'html_sha256': s.get('html_sha256'),
                 'read_at_utc': utc_from_kst(s.get('read_at_kst'))} for s in case['sources']]
    return [{'url': case.get('source') or case.get('viewer'), 'part': None, 'html_sha256': None, 'read_at_utc': None}]


def document_record(case):
    receipt = case['receipt']
    evidence = _evidence_from_case(case)
    reads = sorted(e['read_at_utc'] for e in evidence if e['read_at_utc'])
    return envelope('disclosure_document', receipt, {
        'receipt_no': receipt, 'corp_code': None, 'corp_code_status': 'unmapped',
        'company_name': case['company'], 'title': case['title'], 'kind': _document_kind(case['title']),
        'receipt_date_kst': _receipt_date(receipt), 'published_at_utc': None, 'published_precision': 'date',
        'collected_at_utc': None, 'read_at_utc': reads[0] if reads else None,
        'viewer_url': case.get('viewer') or case.get('source'), 'evidence': evidence})


def original_document_record(relation_case, company):
    """An original found only through the DART-009A version list: title and receipt date only."""
    payload = relation_case['expected']
    original = payload['corrects_document_id']
    version = next(v for v in relation_case['original_family'] if v['receipt'] == original)
    title = re.sub(r'^\d{4}\.\d{2}\.\d{2}\s*', '', version['label'])
    page = next(e for e in payload['evidence'] if e['url'].endswith(f'rcpNo={original}'))
    return envelope('disclosure_document', original, {
        'receipt_no': original, 'corp_code': None, 'corp_code_status': 'unmapped', 'company_name': company,
        'title': title, 'kind': _document_kind(title), 'receipt_date_kst': _receipt_date(original),
        'published_at_utc': None, 'published_precision': 'date', 'collected_at_utc': None,
        'read_at_utc': page['read_at_utc'], 'viewer_url': page['url'],
        'evidence': [{'url': page['url'], 'part': None, 'html_sha256': page['html_sha256'],
                      'read_at_utc': page['read_at_utc'], 'element': page['element']}]})


def relation_record(relation_case):
    rec = cl.record(relation_case['expected'])
    if rec['record_type'] != 'disclosure_relation':
        raise ContractError('format', 'a held relation is not exported')
    return envelope(rec['record_type'], rec['producer_record_id'], rec['payload'], rec['revision'])


def _verified_numbers(item):
    case = item['case']
    if item.get('origin') == 'dart005':
        return [{'id': name, 'kind': 'reference_fact', 'value': value, 'unit': unit, 'status': 'reference_fact'}
                for name, value, unit in item['numbers']]
    t = trace(item['summary'], case['input'])
    # The matched summary text is not exported (summary text stays out by default).
    return [{'kind': x['kind'], 'value': x['value'], 'unit': x['unit'], 'status': x['status']}
            for x in t['items'] if x['status'] in ('supported', 'supported_converted')]


def _flags(item):
    if item.get('origin') == 'dart005':
        return {'unsupported_number': None, 'unknown_as_zero': None}  # not traced: unknown, not 0
    return {'unsupported_number': int(item['flags'].get('unsupported_number', 0)),
            'unknown_as_zero': int(item['flags'].get('unknown_as_zero', 0))}


def analysis_record(engine_input, result, item, policy, *, include_summary=False, revision=1):
    meta = engine_input.meta
    final = result.final_grade
    exported = ge.to_record(result)
    return envelope('disclosure_analysis', f'{engine_input.receipt_no}:analysis', {
        'document_ref': {'receipt_no': engine_input.receipt_no, 'input_sha256': item['case']['input_sha256']},
        'summary_sha256': meta['summary_sha256'],
        'summary_text': item['summary'] if include_summary else None,
        'summary_transfer': 'included' if include_summary else SUMMARY_PENDING,
        'verified_numbers': _verified_numbers(item), 'flags': _flags(item),
        'final_grade': final, 'model_grade': result.model_grade, 'reasons': list(result.reasons),
        'v1_compat': V1_COMPAT[final], 'confidence': exported['confidence'],
        'probabilities': exported['probabilities'],
        'models': {'summary': FLASH, 'decision': DECISION},
        'prompt_versions': {'summary': SUMMARY_PROMPT_VERSION, 'decision': meta['prompt_version']},
        'request_sha256': meta['request_sha256'],
        'criteria_sha256': meta['criteria_sha256'], 'rules_sha256': meta['rules_sha256'],
        'policy_sha256': result.policy_sha256, 'policy_version': policy['version'],
        'engine_version': result.engine_version, 'analyzed_at_utc': meta['decided_at_utc'],
        'needs_review': final == 'review'}, revision)


def earnings_records(rows, targets):
    out = []
    for key, receipt, title, creator, link, pub in rows:
        item = {'item_key': key, 'receipt_no': receipt, 'title_original': title, 'creator_original': creator}
        state, reason, values = classify_earnings(item, targets)
        if state != 'queued':
            continue
        (receipt_no, _, _, company_name, _, _, kind, basis, correction) = values
        out.append(envelope('earnings_queue_item', receipt_no, {
            'receipt_no': receipt_no, 'queue_state': 'held', 'v2_routing': reason,
            'correction_kind': correction or 'original', 'disclosure_type': kind, 'statement_basis': basis,
            'company_name': company_name, 'corp_code': None, 'corp_code_status': 'unmapped',
            'document_ref': {'receipt_no': receipt_no, 'viewer_url': link}}))
    return out


def build_records(inputs, *, include_summary=False):
    ledger = RecordLedger()
    company = {}
    for case_item in inputs['cases'].values():
        ledger.add(document_record(case_item['case']))
        company[case_item['case']['receipt']] = case_item['case']['company']
    book = cl.RelationBook()
    for rel in inputs['relations']:
        if book.add(rel['expected']) != 'added':
            raise ContractError('format', f"relation not added: {rel['receipt']}")
        ledger.add(relation_record(rel))
        original = rel['expected']['corrects_document_id']
        if original not in company:
            ledger.add(original_document_record(rel, company[rel['receipt']]))
    for (_, receipt), (engine_input, _, _) in inputs['engine_items'].items():
        result = ge.evaluate(engine_input, inputs['policy'])
        ledger.add(analysis_record(engine_input, result, inputs['cases'][receipt], inputs['policy'],
                                   include_summary=include_summary))
    for rec in earnings_records(inputs['earnings_rows'], inputs['earnings_targets']):
        ledger.add(rec)
    return ledger.sorted_records()


# ---- files ------------------------------------------------------------------------------------------------

def _jsonl(records):
    return ''.join(json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n'
                   for r in records).encode('utf-8')


def transport_keys(records):
    """C1: `dart:<receipt>` dashboard keys, one per document receipt; not the central idempotency key."""
    receipts = sorted(r['producer_record_id'] for r in records if r['record_type'] == 'disclosure_document')
    return [{'receipt_no': r, 'dashboard_event_id': f'dart:{r}'} for r in receipts]


def export(out_dir, inputs, *, now_utc, include_summary=False):
    """Write <record_type>.jsonl (sorted keys and lines, LF) and manifest.json into `out_dir`."""
    if not UTC_TEXT.match(now_utc):
        raise ValueError('now_utc must be a UTC ...Z time')
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    records = build_records(inputs, include_summary=include_summary)
    files = {}
    for rtype in RECORD_TYPES:
        data = _jsonl([r for r in records if r['record_type'] == rtype])
        (out / f'{rtype}.jsonl').write_bytes(data)
        files[f'{rtype}.jsonl'] = sha256_bytes(data)
    manifest = {
        'contract_version': CONTRACT_VERSION, 'producer': PRODUCER, 'generated_at_utc': now_utc,
        'counts': {t: sum(1 for r in records if r['record_type'] == t) for t in RECORD_TYPES},
        'files': files, 'inputs_sha256': inputs['input_sha256'],
        'settings': {'summary_transfer': 'included' if include_summary else SUMMARY_PENDING,
                     'published_time': 'receipt_date_only', 'corp_code': 'unmapped'},
        'identity': ['producer', 'record_type', 'producer_record_id', 'revision'],
        'transport_keys': transport_keys(records),
    }
    data = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=1) + '\n').encode('utf-8')
    (out / 'manifest.json').write_bytes(data)
    return manifest


def read_export(out_dir):
    """Read an export back, check file hashes, counts and every record; return {record_type: [records]}."""
    out = Path(out_dir)
    manifest = json.loads((out / 'manifest.json').read_text(encoding='utf-8'))
    if manifest['contract_version'].split('.')[0] != SUPPORTED_MAJOR or manifest['producer'] != PRODUCER:
        raise ContractError('version', 'unsupported manifest')
    ledger, result = RecordLedger(), {}
    for rtype in RECORD_TYPES:
        raw = (out / f'{rtype}.jsonl').read_bytes()
        if sha256_bytes(raw) != manifest['files'][f'{rtype}.jsonl']:
            raise ContractError('format', f'{rtype}.jsonl differs from the manifest')
        if b'\r' in raw:
            raise ContractError('format', f'{rtype}.jsonl is not LF')
        records = [json.loads(line) for line in raw.decode('utf-8').splitlines()]
        for r in records:
            if r['record_type'] != rtype:
                raise ContractError('format', f'{rtype}.jsonl holds a {r["record_type"]}')
            ledger.add(r)
        keys = [(r['producer_record_id'], r['revision']) for r in records]
        if keys != sorted(keys):
            raise ContractError('format', f'{rtype}.jsonl is not sorted')
        if len(records) != manifest['counts'][rtype]:
            raise ContractError('format', f'{rtype} count differs from the manifest')
        result[rtype] = records
    if manifest['transport_keys'] != transport_keys([r for rs in result.values() for r in rs]):
        raise ContractError('format', 'transport key table differs from the documents')
    return result
