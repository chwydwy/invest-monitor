"""DART-009C: policy v3-provisional replay (part A) and the correction diff-block comparison (part B).

A  The provisional policy v3 (critical_guard 0.40, low_confidence 0.55, correction pass_through) replayed on
   the 112 stored answers (DART-010B new 58 and the DART-008 replay inputs, old 54). No calls.
B  For every correction whose original is confirmed (DART-010 18, old 54: 11), the stored Decision request
   (control, never re-called) gets a deterministic diff block appended to its input: item, value before,
   value after, taken only from correction_diff.summarize. No judgement, size words or grades. A case whose
   table cannot be read is not sent ('diff_unavailable'). One gemini-decision-1 call each, cap 32, no retries.
   Instructions (dart007-decision-v3), criteria and type rules are unchanged; the request format is
   recorded as dart009c-diff-v1. The block format below is committed before any call and not changed after.
"""

import argparse
import dataclasses
import hashlib
import json
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

from . import comprehensive_trial as ct
from . import correction_diff as cd
from . import decision_compare as dc
from . import grade_engine as ge
from . import grade_replay as gr
from . import new_sample_summary as ns
from .candidate_summary import OPERATORS, fixed_path
from .decision_trial import MIN_INTERVAL, kst, tier_fields
from .disclosure_type import split_title
from .gemini_budget import Ledger, Limits, minute_wait, pacific_day
from .gemini_contract import DECISION, InvalidAnswer, Response, decision_call, parse_decision, usage
from .gemini_trial import ENDPOINTS, KEY_ENV, _classify, _post
from .importance_eval import CRITERIA_SHA256, PROMPT_VERSION_V3
from .importance_eval import load_expected as load_old_expected
from .summary_trial import PROJECT, STOP_REASONS
from .trial_key import load_key


FIXTURES = Path(__file__).with_name('fixtures')
POLICY_V3 = FIXTURES / 'dart008_engine_policy_v3.json'
POLICY_V3_VERSION = 'dart008-policy-v3-provisional'
POLICY_V3_SHA256 = '918f32635e31d98d210bd1bf196daf99fe1b3c686388aca6b5226a362057aa32'
REQUEST_FORMAT = 'dart009c-diff-v1'
DB_NAME = 'dart009c-decision.sqlite3'
EARLIER_DBS = ct.EARLIER_DBS | {ct.FLASH_DB, ct.DECISION_DB}
CAP = 32
MAX_ITEMS = 40
LAYOUTS = cd.FIXTURE_LAYOUTS  # the old DART-005 excerpts use the arrow layout; other inputs parse the same
BLOCK_HEADER = '[정정 전후 차이]'
REQUESTS_HASH = '2bd7c448c8a00515bb77baabd66f69f7e4789dadf4c602c6fdc5554001ea262e'
TABLE = 'dart009c_decision'
# What changed in the 11 old corrections, from the DART-009A table (number changes -> number, else date
# changes -> date, else text); written before any 009C result.
OLD_CHANGE_KIND = {'20260202801571': 'number', '20261109000003': 'text', '20260116900548': 'number',
                   '20261130800418': 'number', '20260527800625': 'number', '20260617000504': 'number',
                   '20261123000383': 'date', '20261203800147': 'date', '20261130901213': 'text',
                   '20261111000261': 'date', '20261203800503': 'number'}


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# --- part A: policy v3 ---

def write_policy_v3(target=POLICY_V3):
    text = ('{"version":"%s","critical_guard":{"min_critical_probability":0.40},'
            '"low_confidence":{"min_confidence":0.55},"correction":{"unresolved_original":"pass_through"}}\n'
            % POLICY_V3_VERSION)
    ge.validate_policy(json.loads(text))
    Path(target).write_bytes(text.encode('utf-8'))


def load_policy_v3(path=POLICY_V3, pinned=None):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != (pinned or POLICY_V3_SHA256):
        raise ValueError('policy v3 file differs from the recorded file')
    policy = ge.validate_policy(json.loads(raw.decode('utf-8')))
    if policy['version'] != POLICY_V3_VERSION:
        raise ValueError('not the v3-provisional policy')
    return policy


def new_items():
    """DART-010B stored answers as engine inputs (receipt -> (EngineInput, expected, seq))."""
    flash = fixed_path(SimpleNamespace(db_name=ct.FLASH_DB))
    decide = fixed_path(SimpleNamespace(db_name=ct.DECISION_DB))
    summaries = ct.load_summaries()
    requests = ct.decision_requests(summaries)
    decisions = ct.decisions_of(ct.decision_report(decide)['rows'], requests)
    del flash
    return ct.engine_items(summaries, decisions, ct.load_expected(), requests)


def replay_v3(policy=None, new=None, old=None):
    policy = load_policy_v3() if policy is None else policy
    new = new_items() if new is None else new
    old = gr.engine_inputs() if old is None else old
    pairs = {'new': [(ge.evaluate(i, policy), e) for i, e, _ in new.values()],
             'old': [(ge.evaluate(i, policy), e) for i, e, _ in old.values()]}
    pairs['combined'] = pairs['new'] + pairs['old']
    cases = []
    for group, items in (('new', new), ('old', old)):
        for key, (item, expected, seq) in items.items():
            r = ge.evaluate(item, policy)
            cases.append({'group': group, 'key': list(key) if isinstance(key, tuple) else key, 'seq': seq,
                          'company': item.company, 'expected': expected, 'model_grade': r.model_grade,
                          'final_grade': r.final_grade, 'reasons': list(r.reasons)})
    return {'policy': policy, 'policy_sha256': ge.policy_sha256(policy), 'policy_file_sha256': file_hash(POLICY_V3),
            'tally': {k: ct.tally(v) for k, v in pairs.items()}, 'cases': cases}


# --- part B: diff block ---

def diff_rows(text):
    """Rows that differ (changed or unparsed), in table order; None when no correction table can be read."""
    summary = cd.summarize(text, LAYOUTS)
    rows = [r for r in (summary['rows'] or []) if r['status'] != 'unchanged']
    return rows or None


def diff_block(text):
    """The deterministic block text, or None (diff_unavailable)."""
    rows = diff_rows(text)
    if rows is None:
        return None
    lines = [BLOCK_HEADER]
    for row in rows[:MAX_ITEMS]:
        lines.append(f"- 항목: {row['item']} | 정정 전: {row['before']} | 정정 후: {row['after']}")
    if len(rows) > MAX_ITEMS:
        lines.append(f'(추가 {len(rows) - MAX_ITEMS}항목 생략)')
    return '\n'.join(lines)


def targets():
    """Confirmed corrections in order: DART-010 (seq order), then old batch B, then old batch C.

    Each: group, key, seq, receipt, company, input, control call, expected, change_kind, link status."""
    out = []
    new_cases = ct.load_cases()
    expected10 = ct.load_expected()
    requests10 = ct.decision_requests()
    for seq, (receipt, case) in enumerate(new_cases.items(), 1):
        if not case['correction'] or case.get('relation', {}).get('status') != 'confirmed':
            continue
        out.append({'group': 'new', 'key': receipt, 'seq': seq, 'receipt': receipt, 'company': case['company'],
                    'title': case['title'], 'input': case['input'], 'expected': expected10[receipt]['grade'],
                    'change_kind': expected10[receipt]['change_kind'],
                    'control_call': requests10[receipt]['call'] if receipt in requests10 else None})
    old_requests = dc.build_requests()
    groups = {'B': (dc.new_cases(), {r: i['grade'] for r, i in ns.load_expected().items()}),
              'C': (dc.old_cases(), load_old_expected())}
    for batch in ('B', 'C'):
        cases, expected = groups[batch]
        for receipt, item in cases.items():
            if not split_title(item['case']['title'])[2]:
                continue
            out.append({'group': batch, 'key': (batch, receipt), 'seq': item['seq'], 'receipt': receipt,
                        'company': item['case']['company'], 'title': item['case']['title'],
                        'input': item['case']['input'], 'expected': expected[receipt],
                        'change_kind': OLD_CHANGE_KIND[receipt],
                        'control_call': old_requests[(batch, receipt)]['call']})
    return out


def block_request(control, block):
    """The control request with the block appended to its input; instructions and choices unchanged."""
    body = json.loads(control.body)
    question = body['questions']['importance']
    return decision_call(body['input'] + '\n\n' + block, question['instructions'], question['criteria'])


def build_requests():
    """receipt -> {'target', 'block', 'call'} for every target; call None when the diff is unavailable."""
    out = {}
    for t in targets():
        block = diff_block(t['input'])
        call = block_request(t['control_call'], block) if block and t['control_call'] else None
        out[t['receipt']] = {'target': t, 'block': block, 'call': call}
    return out


def requests_digest(requests):
    return ct.digest('|'.join(f'{r}:{hashlib.sha256(v["call"].body).hexdigest() if v["call"] else "-"}'
                              for r, v in requests.items()))


def frozen_requests(pinned=None):
    requests = build_requests()
    called = [v for v in requests.values() if v['call']]
    if (len(called) > CAP or any(v['call'].model != DECISION for v in called) or
            requests_digest(requests) != (pinned or REQUESTS_HASH)):
        raise ValueError('DART-009C requests are not pinned or differ from the pinned requests')
    return requests


# --- ledger (DART-007C rules) ---

SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart009c_decision (
    id INTEGER PRIMARY KEY, receipt TEXT NOT NULL UNIQUE, grp TEXT NOT NULL, seq INTEGER NOT NULL,
    model TEXT NOT NULL, prompt_version TEXT NOT NULL, request_format TEXT NOT NULL, request_hash TEXT NOT NULL,
    run_id INTEGER NOT NULL, started REAL NOT NULL, pacific_day TEXT NOT NULL, estimated_input INTEGER NOT NULL,
    state TEXT NOT NULL, reason TEXT, http_status INTEGER, elapsed_ms INTEGER, usage TEXT,
    choice TEXT, confidence REAL, probabilities TEXT, tier_fields TEXT, response TEXT
)
'''
RUN_SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart009c_decision_run (
    id INTEGER PRIMARY KEY, started REAL NOT NULL, operator TEXT NOT NULL, key_source TEXT NOT NULL,
    project TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL, request_format TEXT NOT NULL,
    attempt_cap INTEGER NOT NULL, calls INTEGER NOT NULL, min_interval REAL NOT NULL, limits TEXT NOT NULL,
    criteria_sha256 TEXT NOT NULL, requests_sha256 TEXT NOT NULL, key_path TEXT NOT NULL
)
'''


def checked(path):
    from .replay import checked_db
    path, exists = checked_db(path)
    if path.name in EARLIER_DBS or path.name != DB_NAME:
        raise ValueError('Earlier or foreign trial databases must not be used')
    return path, exists


def tables(db):
    db.execute(SCHEMA)
    db.execute(RUN_SCHEMA)


def report(path):
    path, exists = checked(path)
    if not exists:
        return {'runs': [], 'rows': []}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute('SELECT 1 FROM sqlite_master WHERE name=? AND type=?', (TABLE, 'table')).fetchone():
            raise ValueError('This is not the DART-009C database')
        return {'runs': [dict(r) for r in db.execute(f'SELECT * FROM {TABLE}_run ORDER BY id')],
                'rows': [dict(r) for r in db.execute(f'SELECT * FROM {TABLE} ORDER BY id')]}


def start_run(path, operator, key_source, limits, now, requests, key_path='-'):
    if operator not in OPERATORS or key_source not in ('stored-key', 'mock'):
        raise ValueError('Record who runs the trial and where the key comes from')
    checked(path)
    calls = sum(1 for v in requests.values() if v['call'])
    with Ledger(path).write() as db:
        tables(db)
        return db.execute('''INSERT INTO dart009c_decision_run (started, operator, key_source, project, model,
            prompt_version, request_format, attempt_cap, calls, min_interval, limits, criteria_sha256,
            requests_sha256, key_path) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                          (now, operator, key_source, PROJECT, DECISION, PROMPT_VERSION_V3, REQUEST_FORMAT, CAP,
                           calls, MIN_INTERVAL, json.dumps([limits.rpm, limits.tpm, limits.rpd]), CRITERIA_SHA256,
                           requests_digest(requests), str(key_path))).lastrowid


def _reserve(db, run_id, receipt, item, limits, now):
    call = item['call']
    if db.execute(f"SELECT 1 FROM {TABLE} WHERE state IN ('reserved','stopped')").fetchone():
        return 'previous_stop_or_uncertain'
    if [r[0] for r in db.execute(f'SELECT state FROM {TABLE} ORDER BY id DESC LIMIT 2')] == ['invalid', 'invalid']:
        return 'consecutive_invalid'
    if db.execute(f'SELECT 1 FROM {TABLE} WHERE receipt=?', (receipt,)).fetchone():
        return 'already_reserved'
    if db.execute(f'SELECT COUNT(*) FROM {TABLE}').fetchone()[0] >= CAP:
        return 'trial_cap'
    last = db.execute(f'SELECT MAX(started) FROM {TABLE}').fetchone()[0]
    if last is not None and now - last < MIN_INTERVAL:
        return 'interval'
    day, _ = pacific_day(now)
    if db.execute(f'SELECT COUNT(*) FROM {TABLE} WHERE pacific_day=?', (day,)).fetchone()[0] >= limits.rpd:
        return 'local_rpd'
    window = db.execute(f'SELECT started, estimated_input FROM {TABLE} WHERE started>? ORDER BY started',
                        (now - 60,)).fetchall()
    if call.estimated_input > limits.tpm or minute_wait(window, call.estimated_input, limits, now) > now:
        return 'local_rpm_or_tpm'
    target = item['target']
    db.execute(f'''INSERT INTO {TABLE} (receipt,grp,seq,model,prompt_version,request_format,request_hash,run_id,
        started,pacific_day,estimated_input,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,'reserved')''',
               (receipt, target['group'], target['seq'], call.model, PROMPT_VERSION_V3, REQUEST_FORMAT,
                hashlib.sha256(call.body).hexdigest(), run_id, now, day, call.estimated_input))
    return None


def attempt(path, run_id, receipt, limits, transport, requests, *, clock=time.time):
    checked(path)
    item = requests.get(receipt)
    if item is None or item['call'] is None or item['call'].model != DECISION:
        raise ValueError('Only the pinned diff-block requests are allowed')
    with Ledger(path).write() as db:
        tables(db)
        if stop := _reserve(db, run_id, receipt, item, limits, clock()):
            return stop
    call = item['call']
    start = time.monotonic()
    http_status = answer = data = None
    tokens, tiers = {}, []
    try:
        response = transport(ENDPOINTS[DECISION], call.body)
    except (URLError, OSError, HTTPException) as exc:
        timeout = isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError)
        state, reason = 'stopped', 'timeout' if timeout else 'network_error'
    else:
        if not isinstance(response, Response):
            raise TypeError('Expected Gemini response')
        http_status, data = response.status, response.data
        tokens = usage(DECISION, data)
        tiers = tier_fields(data)
        result, _ = _classify(call, response, clock(), 0)
        reason = result.reason
        if reason in STOP_REASONS or http_status != 200:
            state = 'stopped'
        elif tokens.get('output', 0) != 0:
            state, reason = 'stopped', 'output_tokens'
        elif result.state == 'complete':
            state, reason, answer = 'answered', 'ok', result.value
        else:
            state = 'invalid'
    elapsed = round((time.monotonic() - start) * 1000)
    with Ledger(path).write() as db:
        db.execute(f'''UPDATE {TABLE} SET state=?,reason=?,http_status=?,elapsed_ms=?,usage=?,choice=?,confidence=?,
            probabilities=?,tier_fields=?,response=? WHERE receipt=? AND state='reserved' ''',
                   (state, reason, http_status, elapsed, json.dumps(tokens), answer and answer['choice'],
                    answer and answer['confidence'], answer and json.dumps(answer['probabilities']),
                    json.dumps(tiers), None if data is None else json.dumps(data, ensure_ascii=False), receipt))
    return state


def run(path, run_id, limits, transport, requests, *, clock=time.time, sleep=time.sleep):
    first = True
    for receipt, item in requests.items():
        if item['call'] is None:
            continue
        if not first:
            sleep(MIN_INTERVAL + 0.5)
        status = attempt(path, run_id, receipt, limits, transport, requests, clock=clock)
        if status == 'already_reserved':
            continue
        first = False
        if status not in ('answered', 'invalid'):
            return status
    return 'all_attempted'


# --- evaluation (criteria B.3 fixed before results) ---

def control_items(new=None, old=None):
    new = new_items() if new is None else new
    old = gr.engine_inputs() if old is None else old
    out = {}
    for t in targets():
        item, expected, _ = (new if t['group'] == 'new' else old)[t['key']]
        out[t['receipt']] = (item, expected)
    return out


def evaluate(rows, requests, policy, controls):
    """Control and diff-block answers through policy v3 on the same (called and answered) set."""
    answers = {}
    for row in rows:
        call = requests[row['receipt']]['call']
        if row['state'] == 'answered':
            data = json.loads(row['response']) if isinstance(row['response'], str) else row['response']
            try:
                answers[row['receipt']] = {'state': 'answered', **parse_decision(data, call)}
            except (InvalidAnswer, AttributeError, TypeError, ValueError, KeyError):
                answers[row['receipt']] = {'state': 'invalid'}
        else:
            answers[row['receipt']] = {'state': 'invalid'}
    cases = []
    for receipt, v in requests.items():
        t = v['target']
        control_item, expected = controls[receipt]
        control = ge.evaluate(control_item, policy)
        entry = {'group': t['group'], 'seq': t['seq'], 'receipt': receipt, 'company': t['company'],
                 'expected': expected, 'change_kind': t['change_kind'],
                 'diff_items': len(diff_rows(t['input']) or []), 'diff_available': v['block'] is not None,
                 'control': {'model': control.model_grade, 'final': control.final_grade,
                             'confidence': control.confidence, 'probabilities': control.probabilities,
                             'reasons': list(control.reasons)}}
        if receipt in answers:
            new = ge.evaluate(dataclasses.replace(control_item, decision=answers[receipt]), policy)
            entry['block'] = {'model': new.model_grade, 'final': new.final_grade, 'confidence': new.confidence,
                              'probabilities': new.probabilities, 'reasons': list(new.reasons)}
        else:
            entry['block'] = None
        cases.append(entry)
    same = [c for c in cases if c['block'] is not None]

    def wrong(final, expected):
        return final not in ('review', expected)

    def summary(side):
        out = Counter()
        for c in same:
            r = c[side]
            out['cases'] += 1
            out['model_correct'] += r['model'] == c['expected']
            out['final_correct'] += r['final'] == c['expected']
            out['review'] += r['final'] == 'review'
            out['wrong'] += wrong(r['final'], c['expected'])
            out['critical_missed'] += c['expected'] == 'critical' and r['final'] in ('exclude', 'normal')
            out['exclude_as_critical'] += c['expected'] == 'exclude' and r['final'] == 'critical'
        return dict(out)

    control, block = summary('control'), summary('block')
    newly_wrong = [c['receipt'] for c in same if c['control']['final'] == c['expected']
                   and wrong(c['block']['final'], c['expected'])]
    criteria = {
        '1_wrong_reduced_by_3': {'control': control.get('wrong', 0), 'block': block.get('wrong', 0),
                                 'met': control.get('wrong', 0) - block.get('wrong', 0) >= 3},
        '2_newly_wrong_at_most_1': {'cases': newly_wrong, 'met': len(newly_wrong) <= 1},
        '3_no_critical_miss_and_no_more_exclude_as_critical': {
            'critical_missed': block.get('critical_missed', 0),
            'exclude_as_critical': [control.get('exclude_as_critical', 0), block.get('exclude_as_critical', 0)],
            'met': block.get('critical_missed', 0) == 0 and
                   block.get('exclude_as_critical', 0) <= control.get('exclude_as_critical', 0)}}
    by_kind = {}
    for kind in sorted({c['change_kind'] for c in same}):
        sub = [c for c in same if c['change_kind'] == kind]
        by_kind[kind] = {side: {'cases': len(sub), 'model_correct': sum(c[side]['model'] == c['expected'] for c in sub),
                                'final_correct': sum(c[side]['final'] == c['expected'] for c in sub),
                                'review': sum(c[side]['final'] == 'review' for c in sub),
                                'wrong': sum(wrong(c[side]['final'], c['expected']) for c in sub)}
                         for side in ('control', 'block')}
    confusion = {side: {e: dict(Counter(c[side][level] or 'none' for c in same if c['expected'] == e))
                        for e in ge.GRADES}
                 for side in ('control', 'block') for level in ('model',)}
    return {'policy_sha256': ge.policy_sha256(policy), 'cases': cases, 'same_set': len(same),
            'unavailable': [c['receipt'] for c in cases if not c['diff_available']],
            'control': control, 'block': block, 'criteria': criteria,
            'all_met': all(v['met'] for v in criteria.values()), 'by_change_kind': by_kind,
            'confusion_model': confusion,
            'confusion_final': {side: {e: dict(Counter(c[side]['final'] for c in same if c['expected'] == e))
                                       for e in ge.GRADES} for side in ('control', 'block')}}


def token_increase(requests):
    pairs = [(v['target']['control_call'].estimated_input, v['call'].estimated_input)
             for v in requests.values() if v['call']]
    return {'cases': len(pairs), 'mean_estimated_increase': round(sum(b - a for a, b in pairs) / len(pairs)),
            'max_estimated_increase': max(b - a for a, b in pairs)} if pairs else None


def export(path, folder):
    requests = frozen_requests()
    data = report(path)
    policy = load_policy_v3()
    result = evaluate(data['rows'], requests, policy, control_items())
    inputs = [{'receipt': r, 'group': v['target']['group'], 'seq': v['target']['seq'],
               'company': v['target']['company'], 'block': v['block'],
               'control_request_sha256': hashlib.sha256(v['target']['control_call'].body).hexdigest(),
               'request_sha256': v['call'] and hashlib.sha256(v['call'].body).hexdigest(),
               'estimated_input': v['call'] and v['call'].estimated_input} for r, v in requests.items()]
    calls = []
    for row in data['rows']:
        item = {k: row[k] for k in ('id', 'receipt', 'grp', 'seq', 'model', 'prompt_version', 'request_format',
                                    'request_hash', 'pacific_day', 'estimated_input', 'state', 'reason',
                                    'http_status', 'elapsed_ms', 'choice', 'confidence')}
        item.update(started_kst=kst(row['started']), usage=json.loads(row['usage']) if row['usage'] else None,
                    probabilities=json.loads(row['probabilities']) if row['probabilities'] else None,
                    tier_fields=json.loads(row['tier_fields']) if row['tier_fields'] else [],
                    response=json.loads(row['response']) if row['response'] else None)
        calls.append(item)
    tokens = Counter()
    for c in calls:
        for k in ('input', 'output', 'total'):
            if c['usage'] and isinstance(c['usage'].get(k), int):
                tokens[k] += c['usage'][k]
    meta = {'excluded': 'API key, request headers and authentication data are not stored in the DB and are not '
                        'exported', 'runs': [dict(r, started_kst=kst(r['started'])) for r in data['runs']],
            'request_format': REQUEST_FORMAT, 'requests_sha256': REQUESTS_HASH,
            'policy_v3_file_sha256': POLICY_V3_SHA256, 'criteria_sha256': CRITERIA_SHA256,
            'token_increase': token_increase(requests), 'decision_tokens': dict(tokens)}
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    ct.write_json(folder / 'decisions.json', {'meta': meta, 'inputs': inputs, 'calls': calls})
    ct.write_json(folder / 'comparison.json', {'meta': meta, 'comparison': result})
    return result


def write_sums(folder):
    folder = Path(folder)
    names = sorted(p.name for p in folder.glob('*.json'))
    (folder / 'SHA256SUMS.txt').write_bytes(''.join(f'{file_hash(folder / n)}  {n}\n' for n in names)
                                            .encode('ascii'))


def main():
    parser = argparse.ArgumentParser(description='DART-009C diff-block Decision comparison')
    commands = parser.add_subparsers(dest='command', required=True)
    execute = commands.add_parser('run')
    execute.add_argument('--verified-free-unlinked', action='store_true')
    execute.add_argument('--limits', nargs=3, type=int, required=True, metavar=('RPM', 'TPM', 'RPD'))
    execute.add_argument('--stored-key', action='store_true')
    execute.add_argument('--operator', choices=OPERATORS, required=True)
    commands.add_parser('status')
    args = parser.parse_args()
    try:
        path = fixed_path(SimpleNamespace(db_name=DB_NAME))
        if args.command == 'status':
            rows = report(path)['rows']
            print(json.dumps({'rows': len(rows), 'states': dict(Counter(r['state'] for r in rows))}, indent=2))
            return 0
        if not args.verified_free_unlinked or not args.stored_key:
            raise ValueError('Confirm the approved Free project and use the DPAPI store (--stored-key)')
        limits = Limits(*args.limits)
        requests = frozen_requests()
        key = load_key()
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', key):
            raise ValueError('Trial key missing or invalid')
        run_id = start_run(path, args.operator, 'stored-key', limits, time.time(), requests,
                           key_path=ns.recorded_key_path())
        status = run(path, run_id, limits, lambda url, body: _post(url, body, key), requests)
        rows = report(path)['rows']
        print(json.dumps({'status': status, 'attempts': len(rows),
                          'states': dict(Counter(r['state'] for r in rows))}, indent=2))
        return 0 if status == 'all_attempted' else 2
    except FileNotFoundError:
        parser.exit(2, 'error: key_registered=false\n')
    except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
        parser.exit(2, f'error: {type(exc).__name__}\n')
    finally:
        os.environ.pop(KEY_ENV, None)


if __name__ == '__main__':
    raise SystemExit(main())
