"""DART-007B1: one Flash-Lite summary for each of the 24 new-sample cases (stage 007b1).

Reuses the DART-005 prompt (dart005-summary-v1), the DPAPI key store, the response checks and the
DART-006B1 ledger rules (reservation per attempt, one main call per receipt, held never re-called,
two held in a row stop). Differences from B1: the inputs are dart007_inputs.json, the output limit is
2,048 tokens, and a main call cut off by MAX_TOKENS may get one supplement call with 4,096 tokens.
At most 30 calls in all, in its own database. No Decision calls; expected grades never enter a request.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

from .candidate_summary import ACCEPTED_TIERS, MIN_INTERVAL, OPERATORS, fixed_path, kst
from .disclosure_type import RULES, classify
from .gemini_budget import Ledger, Limits, minute_wait, pacific_day
from .gemini_contract import FLASH, Response, flash_call
from .gemini_trial import ENDPOINTS, KEY_ENV, _classify, _post
from .number_trace import trace
from .replay import checked_db
from .summary_eval import PROMPT_VERSION, digest, format_ok, prompt_for
from .summary_trial import PROJECT, STOP_REASONS, answer_text, response_service_tier
from .trial_key import key_path, load_key


FIXTURES = Path(__file__).with_name('fixtures')
INPUTS = FIXTURES / 'dart007_inputs.json'
SELECTION = FIXTURES / 'dart007_sample_selection.json'
EXPECTED = FIXTURES / 'dart007_expected.json'
CASE_TYPES = FIXTURES / 'dart007_case_types.json'
SUMMARIES = FIXTURES / 'dart007_summaries.json'
INPUTS_SHA256 = '9756c199ce10811e340269893715b86eec83278102e74d1af4516b051228fd2c'
SELECTION_SHA256 = '0558e23460ac71566da0b190ba469b7b8a035c5a9f73141a0b7c728bb06cfa7f'
RULES_SHA256 = 'f220806f7a0925d3f8a7d3bc3a5f47fb6832f52fbedf32803a050a5afc11ca22'
REQUESTS_HASH = '50ac321709ed86f91a2c26892ab4735bb2845e2f336c442f9b07284faec4cde9'
STAGE = '007b1'
DB_NAME = 'dart-007b1-flash.sqlite3'
DB_SPEC = SimpleNamespace(db_name=DB_NAME)
FORBIDDEN_DB_NAMES = {'dart-005-quality.sqlite3', 'dart-005a-live.sqlite3', 'dart-006b1-flash.sqlite3',
                      'dart-006b1s-flash.sqlite3', 'dart-006b2-decision.sqlite3'}
CASES = 24
CAP = 30
MAIN_TOKENS = 2048
SUPPLEMENT_TOKENS = 4096
GRADES = ('exclude', 'normal', 'critical')
RULE_LABELS = ('확정', '제안', '없음', '정정원칙')
FLAGS = ('unsupported_number', 'unknown_as_zero')
NOTE = ('DART-007B1: output limit 2048 (B1 used 1024); a MAX_TOKENS main call may be supplemented once '
        'with 4096')
TABLE = 'dart007b1_summary'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart007b1_summary (
    attempt INTEGER PRIMARY KEY, seq INTEGER NOT NULL, receipt TEXT NOT NULL, kind TEXT NOT NULL,
    max_output_tokens INTEGER NOT NULL, model TEXT NOT NULL, input_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL, request_hash TEXT NOT NULL, run_id INTEGER NOT NULL,
    started REAL NOT NULL, pacific_day TEXT NOT NULL, estimated_input INTEGER NOT NULL,
    state TEXT NOT NULL, reason TEXT, http_status INTEGER, finish_reason TEXT, service_tier TEXT,
    elapsed_ms INTEGER, actual_input INTEGER, usage TEXT, output TEXT,
    UNIQUE (receipt, kind)
)
'''
RUN_SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart007b1_run (
    id INTEGER PRIMARY KEY, started REAL NOT NULL, operator TEXT NOT NULL, key_source TEXT NOT NULL,
    project TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL, attempt_cap INTEGER NOT NULL,
    min_interval REAL NOT NULL, limits TEXT NOT NULL, inputs_sha256 TEXT NOT NULL,
    selection_sha256 TEXT NOT NULL, requests_sha256 TEXT NOT NULL, stage TEXT NOT NULL,
    max_output_tokens INTEGER NOT NULL, supplement_tokens INTEGER NOT NULL, key_path TEXT NOT NULL,
    note TEXT NOT NULL
)
'''


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_cases(inputs=INPUTS, selection=SELECTION):
    """The 24 frozen inputs in table order (#1-#24); file, selection and per-case hashes are re-checked."""
    if file_hash(inputs) != INPUTS_SHA256 or file_hash(selection) != SELECTION_SHA256:
        raise ValueError('DART-007 inputs or selection differ from the frozen files')
    cases = json.loads(Path(inputs).read_text(encoding='utf-8'))['cases']
    picks = [p['receipt'] for p in json.loads(Path(selection).read_text(encoding='utf-8'))['picks']]
    if len(cases) != CASES or [c['receipt'] for c in cases] != picks:
        raise ValueError('DART-007 inputs do not follow the selection order')
    for case in cases:
        receipt = case['receipt']
        if (not re.fullmatch(r'[0-9]{14}', receipt) or not case['input'].strip() or
                digest(case['input']) != case['input_sha256'] or
                not case['viewer'].endswith(f'rcpNo={receipt}') or not case['sources'] or
                any(f'rcpNo={receipt}&' not in s['url'] or not s['read_at_kst'] or len(s['html_sha256']) != 64
                    for s in case['sources'])):
            raise ValueError(f'DART-007 input mismatch: {receipt}')
    return {case['receipt']: case for case in cases}


def positions():
    return {receipt: seq for seq, receipt in enumerate(load_cases(), 1)}


def request(case, tokens=MAIN_TOKENS):
    return flash_call(prompt_for(case), max_output_tokens=tokens)


def requests_digest(cases):
    return digest('|'.join(hashlib.sha256(request(case).body).hexdigest() for case in cases.values()))


def frozen_cases(expected_hash=None):
    cases = load_cases()
    if PROMPT_VERSION != 'dart005-summary-v1':
        raise ValueError('DART-007B1 uses the dart005-summary-v1 prompt')
    if requests_digest(cases) != (expected_hash or REQUESTS_HASH):
        raise ValueError('DART-007B1 requests differ from the approved requests')
    return cases


def load_expected(path=EXPECTED):
    """Expected grades with rule and borderline marks; never part of a request."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))['expected']
    if list(data) != list(load_cases()):
        raise ValueError('DART-007 expected grades do not cover the 24 cases in order')
    for receipt, item in data.items():
        if (item['grade'] not in GRADES or item['rule'] not in RULE_LABELS or
                type(item['borderline']) is not bool):
            raise ValueError(f'invalid expected grade: {receipt}')
    return data


def case_types():
    """Classifier result for each case (DART-007C input); the classifier and rules are not changed."""
    if file_hash(RULES) != RULES_SHA256:
        raise ValueError('DART-007 type rules differ from the F2 rules file')
    return {receipt: classify(case['title']) for receipt, case in load_cases().items()}


def write_json(path, data):
    Path(path).write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))


def write_case_types(path=CASE_TYPES):
    cases = load_cases()
    write_json(path, {'note': 'DART-007B1: 24건의 유형 분류 결과(disclosure_type.classify, 규칙 파일 F2). '
                              'DART-007C Decision 기준 주입 입력.',
                      'rules_sha256': RULES_SHA256, 'inputs_sha256': INPUTS_SHA256,
                      'types': [{'seq': seq, 'receipt': r, 'company': cases[r]['company'], 'title': cases[r]['title'],
                                 'types': types} for seq, (r, types) in enumerate(case_types().items(), 1)]})


def checked(path):
    path, exists = checked_db(path)
    if path.name in FORBIDDEN_DB_NAMES or path.name != DB_NAME and path.name.startswith('dart-00'):
        raise ValueError('Earlier trial databases must not be used')
    return path, exists


def tables(db):
    db.execute(SCHEMA)
    db.execute(RUN_SCHEMA)


def start_run(path, operator, key_source, limits, now, key_path='-'):
    if operator not in OPERATORS or key_source not in ('stored-key', 'mock'):
        raise ValueError('Record who runs the trial and where the key comes from')
    checked(path)
    cases = frozen_cases()
    with Ledger(path).write() as db:
        tables(db)
        cursor = db.execute('''INSERT INTO dart007b1_run (started, operator, key_source, project, model,
            prompt_version, attempt_cap, min_interval, limits, inputs_sha256, selection_sha256, requests_sha256,
            stage, max_output_tokens, supplement_tokens, key_path, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                            (now, operator, key_source, PROJECT, FLASH, PROMPT_VERSION, CAP, MIN_INTERVAL,
                             json.dumps([limits.rpm, limits.tpm, limits.rpd]), file_hash(INPUTS),
                             file_hash(SELECTION), requests_digest(cases), STAGE, MAIN_TOKENS, SUPPLEMENT_TOKENS,
                             str(key_path), NOTE))
        return cursor.lastrowid


def report(path):
    path, exists = checked(path)
    if not exists:
        return {'runs': [], 'rows': []}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute('SELECT 1 FROM sqlite_master WHERE name=? AND type=?', (TABLE, 'table')).fetchone():
            raise ValueError('This is not a DART-007B1 database')
        return {'runs': [dict(r) for r in db.execute('SELECT * FROM dart007b1_run ORDER BY id')],
                'rows': [dict(r) for r in db.execute(f'SELECT * FROM {TABLE} ORDER BY attempt')]}


def reserve(path, run_id, seq, kind, case, call, limits, now):
    with Ledger(path).write() as db:
        tables(db)
        if db.execute(f"SELECT 1 FROM {TABLE} WHERE state IN ('reserved','stopped')").fetchone():
            return 'previous_stop_or_uncertain'
        last_two = [r[0] for r in db.execute(f'SELECT state FROM {TABLE} ORDER BY attempt DESC LIMIT 2')]
        if last_two == ['held', 'held']:
            return 'consecutive_held'
        if db.execute(f'SELECT 1 FROM {TABLE} WHERE receipt=? AND kind=?', (case['receipt'], kind)).fetchone():
            return 'already_reserved'
        if kind == 'supplement' and not db.execute(
                f"""SELECT 1 FROM {TABLE} WHERE receipt=? AND kind='main' AND state='held'
                    AND finish_reason='MAX_TOKENS'""", (case['receipt'],)).fetchone():
            return 'not_truncated'
        count = db.execute(f'SELECT COUNT(*) FROM {TABLE}').fetchone()[0]
        if count >= CAP:
            return 'trial_cap'
        last = db.execute(f'SELECT MAX(started) FROM {TABLE}').fetchone()[0]
        if last is not None and now - last < MIN_INTERVAL:
            return 'interval'
        day, _ = pacific_day(now)
        if db.execute(f'SELECT COUNT(*) FROM {TABLE} WHERE pacific_day=?', (day,)).fetchone()[0] >= limits.rpd:
            return 'local_rpd'
        window = db.execute(f'''SELECT started, MAX(estimated_input, COALESCE(actual_input,0))
            FROM {TABLE} WHERE started>? ORDER BY started''', (now - 60,)).fetchall()
        if call.estimated_input > limits.tpm or minute_wait(window, call.estimated_input, limits, now) > now:
            return 'local_rpm_or_tpm'
        db.execute(f'''INSERT INTO {TABLE} (attempt,seq,receipt,kind,max_output_tokens,model,input_hash,
            prompt_version,request_hash,run_id,started,pacific_day,estimated_input,state)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'reserved')''',
                   (count + 1, seq, case['receipt'], kind, MAIN_TOKENS if kind == 'main' else SUPPLEMENT_TOKENS,
                    call.model, case['input_sha256'], PROMPT_VERSION, hashlib.sha256(call.body).hexdigest(),
                    run_id, now, day, call.estimated_input))
    return None


def attempt(path, run_id, receipt, kind, call, limits, transport, *, clock=time.time, redact=lambda t: t):
    checked(path)
    case = frozen_cases().get(receipt)
    tokens = {'main': MAIN_TOKENS, 'supplement': SUPPLEMENT_TOKENS}.get(kind)
    if case is None or tokens is None or call.model != FLASH or call != request(case, tokens):
        raise ValueError('Only the fixed cases and their frozen Flash-Lite requests are allowed')
    if stop := reserve(path, run_id, positions()[receipt], kind, case, call, limits, clock()):
        return stop
    start = time.monotonic()
    http_status = finish = output = tier = None
    usage = {}
    try:
        response = transport(ENDPOINTS[FLASH], call.body)
    except (URLError, OSError, HTTPException) as exc:
        timeout = isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError)
        state, reason = 'stopped', 'timeout' if timeout else 'network_error'
    else:
        if not isinstance(response, Response):
            raise TypeError('Expected Gemini response')
        http_status = response.status
        result, _ = _classify(call, response, clock(), 0)
        finish, usage = result.finish_reason, result.usage or {}
        output = answer_text(response) if http_status == 200 else None
        if output is not None:
            output = redact(output)
        reason = result.reason
        tier = response_service_tier(response.data)
        if reason in STOP_REASONS or http_status != 200:
            state = 'stopped'
        elif tier not in ACCEPTED_TIERS:
            state, reason = 'stopped', 'unexpected_service_tier'
        elif result.state != 'complete':
            state = 'held'
        elif not format_ok(output):
            state, reason = 'held', 'output_format'
        else:
            state, reason = 'summarized', 'shape_valid'
    elapsed = round((time.monotonic() - start) * 1000)
    with Ledger(path).write() as db:
        db.execute(f'''UPDATE {TABLE} SET state=?,reason=?,http_status=?,finish_reason=?,service_tier=?,
            elapsed_ms=?,actual_input=?,usage=?,output=? WHERE receipt=? AND kind=? AND state='reserved' ''',
                   (state, reason, http_status, finish, tier, elapsed, usage.get('input'),
                    json.dumps(usage), output, receipt, kind))
    return state


def run(path, run_id, limits, transport, *, clock=time.time, sleep=time.sleep, redact=lambda t: t):
    """Main calls in table order, then one 4,096-token supplement for each main call cut by MAX_TOKENS."""
    cases = frozen_cases()
    called = False

    def one(receipt, kind):
        nonlocal called
        if called:
            sleep(MIN_INTERVAL + 0.5)
        status = attempt(path, run_id, receipt, kind, request(cases[receipt], MAIN_TOKENS if kind == 'main'
                                                               else SUPPLEMENT_TOKENS),
                         limits, transport, clock=clock, redact=redact)
        if status not in ('already_reserved', 'not_truncated'):
            called = True
        return status

    for receipt in cases:
        status = one(receipt, 'main')
        if status not in ('summarized', 'held', 'already_reserved'):
            return status
    for row in report(path)['rows']:
        if row['kind'] == 'main' and row['state'] == 'held' and row['finish_reason'] == 'MAX_TOKENS':
            status = one(row['receipt'], 'supplement')
            if status not in ('summarized', 'held', 'already_reserved'):
                return status
    rows = [r for r in report(path)['rows'] if r['kind'] == 'main']
    if len(rows) < CASES:
        return 'incomplete'
    return 'all_attempted'


def final_rows(path):
    """One row per case: the supplement when there is one, else the main call."""
    best = {}
    for row in report(path)['rows']:
        if row['receipt'] not in best or row['kind'] == 'supplement':
            best[row['receipt']] = row
    return [best[r] for r in load_cases() if r in best]


def export(path, folder):
    """Write every attempt (no key, headers or auth data), number traces and the flagged list, LF, SHA-256."""
    data = report(path)
    cases = load_cases()
    outputs = []
    for row in data['rows']:
        case = cases[row['receipt']]
        item = {key: row[key] for key in ('attempt', 'seq', 'receipt', 'kind', 'max_output_tokens', 'model',
                                          'prompt_version', 'state', 'reason', 'http_status', 'finish_reason',
                                          'service_tier', 'elapsed_ms', 'pacific_day', 'estimated_input')}
        item.update(company=case['company'], title=case['title'], input_sha256=row['input_hash'],
                    request_sha256=row['request_hash'], started_kst=kst(row['started']),
                    usage=json.loads(row['usage']) if row['usage'] else None, output=row['output'],
                    output_sha256=digest(row['output']) if row['output'] else None,
                    trace=trace(row['output'], case['input']) if row['output'] else None)
        outputs.append(item)
    flagged = [{'attempt': o['attempt'], 'seq': o['seq'], 'receipt': o['receipt'], 'company': o['company'],
                'items': [i for i in o['trace']['items'] if i['status'] in FLAGS]}
               for o in outputs if o['trace'] and any(o['trace']['counts'][f] for f in FLAGS)]
    runs = [dict(r, started_kst=kst(r['started'])) for r in data['runs']]
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    content = {'meta': {'source': DB_NAME + ' (opened read-only, mode=ro)', 'runs': runs, 'attempts': len(outputs),
                        'max_output_tokens': MAIN_TOKENS, 'supplement_tokens': SUPPLEMENT_TOKENS,
                        'excluded': 'API key, request headers and authentication data are not stored in the DB '
                                    'and are not exported'},
               'outputs': outputs, 'flagged': flagged}
    target = folder / 'outputs.json'
    write_json(target, content)
    (folder / 'SHA256SUMS.txt').write_bytes(f'{file_hash(target)}  outputs.json\n'.encode('ascii'))
    return content


def build_summaries(path, source, source_sha256, target=SUMMARIES):
    """dart007_summaries.json from the trial DB (summaries are never edited)."""
    cases = load_cases()
    rows = []
    for row in final_rows(path):
        case = cases[row['receipt']]
        rows.append({'seq': row['seq'], 'receipt': row['receipt'], 'company': case['company'],
                     'title': case['title'], 'model': row['model'], 'prompt_version': row['prompt_version'],
                     'input_sha256': row['input_hash'], 'request_sha256': row['request_hash'],
                     'state': row['state'], 'reason': row['reason'], 'finish_reason': row['finish_reason'],
                     'max_output_tokens': row['max_output_tokens'],
                     'origin': STAGE if row['kind'] == 'main' else STAGE + 's', 'output': row['output'],
                     'output_sha256': digest(row['output']) if row['output'] else None})
    write_json(target, {'note': 'DART-007B1 Flash-Lite 요약(고치지 않음). summarized만 Decision 입력에 쓴다. '
                                'origin 007b1s는 MAX_TOKENS 보충 호출(출력 상한 4,096) 결과다.',
                        'source': source, 'source_sha256': source_sha256, 'summaries': rows})
    return rows


def load_summaries(path=SUMMARIES):
    cases = load_cases()
    summaries = {}
    for row in json.loads(Path(path).read_text(encoding='utf-8'))['summaries']:
        case = cases.get(row['receipt'])
        if case is None or case['input_sha256'] != row['input_sha256']:
            raise ValueError(f"summary input mismatch: {row['receipt']}")
        if row['output'] is not None and digest(row['output']) != row['output_sha256']:
            raise ValueError(f"summary output hash mismatch: {row['receipt']}")
        summaries[row['receipt']] = row
    return summaries


def recorded_key_path():
    """The DPAPI store location without the user's home folder (the key itself is never recorded)."""
    return '~/' + key_path().relative_to(Path.home()).as_posix()


def plan():
    """Call-free preview: order, request hashes and the planning estimate of each main request."""
    return [{'seq': seq, 'receipt': r, 'company': c['company'], 'input_chars': len(c['input']),
             'max_output_tokens': MAIN_TOKENS, 'request_sha256': hashlib.sha256(request(c).body).hexdigest(),
             'estimated_input': request(c).estimated_input}
            for seq, (r, c) in enumerate(frozen_cases().items(), 1)]


def main():
    parser = argparse.ArgumentParser(description='DART-007B1 new-sample Flash-Lite summaries')
    parser.add_argument('--stage', choices=[STAGE], required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    execute = commands.add_parser('run')
    execute.add_argument('--verified-free-unlinked', action='store_true')
    execute.add_argument('--limits', nargs=3, type=int, required=True, metavar=('RPM', 'TPM', 'RPD'))
    execute.add_argument('--stored-key', action='store_true', help='Read the pi5dart key from Windows DPAPI')
    execute.add_argument('--operator', choices=OPERATORS, required=True)
    commands.add_parser('plan')
    commands.add_parser('report')
    out = commands.add_parser('export')
    out.add_argument('--folder', type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == 'plan':
            print(json.dumps(plan(), ensure_ascii=False, indent=2))
            return 0
        path = fixed_path(DB_SPEC)
        if args.command == 'report':
            data = report(path)
            for row in data['rows']:
                row.pop('output', None)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.command == 'export':
            export(path, args.folder)
            print('exported')
            return 0
        if not args.verified_free_unlinked:
            raise ValueError('Confirm the approved Free project, billing and current quota first')
        if not args.stored_key:
            raise ValueError('DART-007B1 reads the key only from the registered DPAPI store (--stored-key)')
        limits = Limits(*args.limits)
        frozen_cases()
        key = load_key()
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', key):
            raise ValueError('Trial key missing or invalid')
        run_id = start_run(path, args.operator, 'stored-key', limits, time.time(), key_path=recorded_key_path())
        status = run(path, run_id, limits, lambda url, body: _post(url, body, key),
                     redact=lambda text: text.replace(key, '[REDACTED]'))
        rows = report(path)['rows']
        print(json.dumps({'status': status, 'project': PROJECT, 'stage': STAGE, 'attempts': len(rows),
                          'rows': [{k: v for k, v in row.items() if k != 'output'} for row in rows]}, indent=2))
        return 0 if status == 'all_attempted' else 2
    except FileNotFoundError:
        parser.exit(2, 'error: key_registered=false (register with: python -m dart_v2.trial_key register)\n')
    except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
        parser.exit(2, f'error: {type(exc).__name__}\n')
    finally:
        os.environ.pop(KEY_ENV, None)


if __name__ == '__main__':
    raise SystemExit(main())
