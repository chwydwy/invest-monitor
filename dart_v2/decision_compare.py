"""DART-007C: Gemini Decision v2 (dart006-decision-v2) against v3 (dart007-decision-v3), one call each.

Batches, in this order:
  A  v2 instructions, the 24 new cases (DART-007B1 summaries)
  B  v3 instructions, the 24 new cases
  C  v3 instructions, the 30 old cases (DART-006B2 inputs, unchanged)
The old 30 v2 answers are the DART-006B2 round-3 answers (frozen in dart007_b2_round3.json), never re-called.
78 calls, cap 80, no retries. The ledger rules are those of DART-006B2. Expected grades, receipts, type keys,
rule states and borderline marks never enter a request; criteria texts do (v3).
"""

import argparse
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
from urllib.error import URLError

from . import decision_trial as b2
from . import new_sample_summary as ns
from .decision_trial import MIN_INTERVAL, OPERATORS, kst, tier_fields
from .disclosure_type import RULES, classify
from .gemini_budget import Ledger, Limits, minute_wait, pacific_day
from .gemini_contract import DECISION, InvalidAnswer, Response, parse_decision, usage
from .gemini_trial import ENDPOINTS, KEY_ENV, _classify, _post
from .importance_eval import (CRITERIA_SHA256, GRADES, PROMPT_VERSION, PROMPT_VERSION_V3, UNSET_RULE, b2_cases,
                              b2_requests, bin_label, candidate_flags, candidate_numbers, decision_input,
                              decision_request, decision_request_v3, digest, evaluate, load_criteria)
from .importance_eval import load_expected as load_old_expected
from .replay import checked_db, test_directory
from .summary_trial import PROJECT, STOP_REASONS
from .trial_key import load_key


FIXTURES = Path(__file__).with_name('fixtures')
B2_ROUND3 = FIXTURES / 'dart007_b2_round3.json'
B2_EVIDENCE_SHA256 = '8ac50cdb72e19e9f315dda9af005dcc2ede304092f0b6110f5a61a6471db9479'
SUMMARIES_SHA256 = '55ab4c062666771f5634d51aa43a8911f1f04de902e9dd4d3825404321238744'
RULES_SHA256 = ns.RULES_SHA256
REQUESTS_HASH = '07ae60f7391f37ce0c13edacadd9f259cbc7c89932a3135c46ba90b674696ced'
DB_NAME = 'dart-007c-decision.sqlite3'
FORBIDDEN_DB_NAMES = {'dart-005-quality.sqlite3', 'dart-005a-live.sqlite3', 'dart-006b1-flash.sqlite3',
                      'dart-006b1s-flash.sqlite3', 'dart-006b2-decision.sqlite3', 'dart-007b1-flash.sqlite3'}
BATCHES = {'A': ('new', PROMPT_VERSION), 'B': ('new', PROMPT_VERSION_V3), 'C': ('old', PROMPT_VERSION_V3)}
CALLS = 78
ATTEMPT_CAP = 80
TABLE = 'dart007c_decision'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart007c_decision (
    id INTEGER PRIMARY KEY, batch TEXT NOT NULL, seq INTEGER NOT NULL, receipt TEXT NOT NULL,
    model TEXT NOT NULL, prompt_version TEXT NOT NULL, request_hash TEXT NOT NULL, run_id INTEGER NOT NULL,
    started REAL NOT NULL, pacific_day TEXT NOT NULL, estimated_input INTEGER NOT NULL,
    state TEXT NOT NULL, reason TEXT, http_status INTEGER, elapsed_ms INTEGER, usage TEXT,
    choice TEXT, confidence REAL, probabilities TEXT, tier_fields TEXT, response TEXT,
    UNIQUE (batch, receipt)
)
'''
RUN_SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart007c_run (
    id INTEGER PRIMARY KEY, started REAL NOT NULL, operator TEXT NOT NULL, key_source TEXT NOT NULL,
    project TEXT NOT NULL, model TEXT NOT NULL, prompt_versions TEXT NOT NULL, attempt_cap INTEGER NOT NULL,
    calls INTEGER NOT NULL, min_interval REAL NOT NULL, limits TEXT NOT NULL, criteria_sha256 TEXT NOT NULL,
    rules_sha256 TEXT NOT NULL, summaries_sha256 TEXT NOT NULL, b2_requests_sha256 TEXT NOT NULL,
    requests_sha256 TEXT NOT NULL, key_path TEXT NOT NULL
)
'''


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def new_cases():
    """The 24 new cases in table order with their frozen summaries, verified numbers, types and flags."""
    if file_hash(ns.SUMMARIES) != SUMMARIES_SHA256 or file_hash(RULES) != RULES_SHA256:
        raise ValueError('DART-007B1 summaries or type rules differ from the frozen files')
    cases, summaries = ns.load_cases(), ns.load_summaries()
    items = {}
    for seq, (receipt, case) in enumerate(cases.items(), 1):
        row = summaries[receipt]
        if row['state'] != 'summarized':
            raise ValueError(f'no usable summary: {receipt}')
        summary = row['output']
        items[receipt] = {'seq': seq, 'case': case, 'summary': summary,
                          'numbers': candidate_numbers(case, summary), 'flags': candidate_flags(case, summary),
                          'types': classify(case['title'])}
    return items


def old_cases():
    """The 30 DART-006B2 cases in B2 order; their v2 requests must equal the pinned B2 requests."""
    cases = b2_cases()
    if b2.requests_digest(b2_requests(cases)) != b2.REQUESTS_HASH:
        raise ValueError('DART-006B2 inputs differ from the pinned B2 requests')
    return {r: dict(item, seq=seq, types=classify(item['case']['title']))
            for seq, (r, item) in enumerate(cases.items(), 1)}


def build_requests(criteria=None):
    """(batch, receipt) -> {'seq', 'call', 'prompt_version', 'types'} in call order A, B, C."""
    criteria = load_criteria() if criteria is None else criteria
    groups = {'new': new_cases(), 'old': old_cases()}
    requests = {}
    for batch, (group, version) in BATCHES.items():
        for receipt, item in groups[group].items():
            if version == PROMPT_VERSION:
                call = decision_request(item['case'], item['summary'], item['numbers'])
            else:
                call = decision_request_v3(item['case'], item['summary'], item['numbers'], item['types'], criteria)
            requests[(batch, receipt)] = {'seq': item['seq'], 'call': call, 'prompt_version': version,
                                          'types': item['types']}
    return requests


def requests_digest(requests):
    return digest('|'.join(f'{b}:{r}:{hashlib.sha256(v["call"].body).hexdigest()}'
                           for (b, r), v in requests.items()))


def frozen_requests(pinned=None):
    requests = build_requests()
    if (len(requests) != CALLS or any(v['call'].model != DECISION for v in requests.values()) or
            requests_digest(requests) != (pinned or REQUESTS_HASH)):
        raise ValueError('DART-007C requests are not pinned or differ from the pinned requests')
    return requests


def checked(path):
    path, exists = checked_db(path)
    if path.name in FORBIDDEN_DB_NAMES or path.name != DB_NAME and path.name.startswith('dart-00'):
        raise ValueError('Earlier trial databases must not be used')
    return path, exists


def tables(db):
    db.execute(SCHEMA)
    db.execute(RUN_SCHEMA)


def start_run(path, operator, key_source, limits, now, requests, key_path='-'):
    if operator not in OPERATORS or key_source not in ('stored-key', 'mock'):
        raise ValueError('Record who runs the trial and where the key comes from')
    checked(path)
    with Ledger(path).write() as db:
        tables(db)
        cursor = db.execute('''INSERT INTO dart007c_run (started, operator, key_source, project, model,
            prompt_versions, attempt_cap, calls, min_interval, limits, criteria_sha256, rules_sha256,
            summaries_sha256, b2_requests_sha256, requests_sha256, key_path) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                            (now, operator, key_source, PROJECT, DECISION,
                             json.dumps({b: v for b, (_, v) in BATCHES.items()}), ATTEMPT_CAP, len(requests),
                             MIN_INTERVAL, json.dumps([limits.rpm, limits.tpm, limits.rpd]), CRITERIA_SHA256,
                             file_hash(RULES), file_hash(ns.SUMMARIES), b2.REQUESTS_HASH,
                             requests_digest(requests), str(key_path)))
        return cursor.lastrowid


def report(path):
    path, exists = checked(path)
    if not exists:
        return {'runs': [], 'rows': []}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute('SELECT 1 FROM sqlite_master WHERE name=? AND type=?', (TABLE, 'table')).fetchone():
            raise ValueError('This is not the DART-007C database')
        return {'runs': [dict(r) for r in db.execute('SELECT * FROM dart007c_run ORDER BY id')],
                'rows': [dict(r) for r in db.execute(f'SELECT * FROM {TABLE} ORDER BY id')]}


def reserve(path, run_id, batch, seq, receipt, item, limits, now):
    call = item['call']
    with Ledger(path).write() as db:
        tables(db)
        if db.execute(f"SELECT 1 FROM {TABLE} WHERE state IN ('reserved','stopped')").fetchone():
            return 'previous_stop_or_uncertain'
        last_two = [r[0] for r in db.execute(f'SELECT state FROM {TABLE} ORDER BY id DESC LIMIT 2')]
        if last_two == ['invalid', 'invalid']:
            return 'consecutive_invalid'
        if db.execute(f'SELECT 1 FROM {TABLE} WHERE batch=? AND receipt=?', (batch, receipt)).fetchone():
            return 'already_reserved'
        if db.execute(f'SELECT COUNT(*) FROM {TABLE}').fetchone()[0] >= ATTEMPT_CAP:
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
        db.execute(f'''INSERT INTO {TABLE} (batch,seq,receipt,model,prompt_version,request_hash,run_id,started,
            pacific_day,estimated_input,state) VALUES(?,?,?,?,?,?,?,?,?,?,'reserved')''',
                   (batch, seq, receipt, call.model, item['prompt_version'], hashlib.sha256(call.body).hexdigest(),
                    run_id, now, day, call.estimated_input))
    return None


def attempt(path, run_id, batch, receipt, call, limits, transport, requests, *, clock=time.time):
    checked(path)
    item = requests.get((batch, receipt))
    if item is None or item['call'] != call or call.model != DECISION:
        raise ValueError('Only the pinned Decision requests of the approved batches are allowed')
    if stop := reserve(path, run_id, batch, item['seq'], receipt, item, limits, clock()):
        return stop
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
            state = 'stopped'  # no automatic retry for any non-200 answer
        elif tokens.get('output', 0) != 0:
            state, reason = 'stopped', 'output_tokens'
        elif result.state == 'complete':
            state, reason, answer = 'answered', 'ok', result.value
        else:
            state = 'invalid'
    elapsed = round((time.monotonic() - start) * 1000)
    with Ledger(path).write() as db:
        db.execute(f'''UPDATE {TABLE} SET state=?,reason=?,http_status=?,elapsed_ms=?,usage=?,choice=?,
            confidence=?,probabilities=?,tier_fields=?,response=? WHERE batch=? AND receipt=? AND state='reserved' ''',
                   (state, reason, http_status, elapsed, json.dumps(tokens),
                    answer and answer['choice'], answer and answer['confidence'],
                    answer and json.dumps(answer['probabilities']), json.dumps(tiers),
                    None if data is None else json.dumps(data, ensure_ascii=False), batch, receipt))
    return state


def run(path, run_id, limits, transport, requests, *, clock=time.time, sleep=time.sleep):
    first = True
    for (batch, receipt), item in requests.items():
        if not first:
            sleep(MIN_INTERVAL + 0.5)
        status = attempt(path, run_id, batch, receipt, item['call'], limits, transport, requests, clock=clock)
        if status == 'already_reserved':
            continue
        first = False
        if status not in ('answered', 'invalid'):
            return status
    return 'all_attempted'


# --- frozen DART-006B2 round-3 answers (old 30, v2) ---

def write_b2_round3(evidence, target=B2_ROUND3):
    """Freeze the 30 round-3 answers from the DART-006B2 evidence file (hash checked)."""
    if file_hash(evidence) != B2_EVIDENCE_SHA256:
        raise ValueError('DART-006B2 evidence differs from the recorded file')
    data = json.loads(Path(evidence).read_text(encoding='utf-8'))
    requests = b2_requests()
    rows = [c for c in data['calls'] if c['round'] == 3]
    if [c['receipt'] for c in rows] != list(requests):
        raise ValueError('DART-006B2 round 3 does not follow the B2 order')
    calls = []
    for c in rows:
        if c['request_hash'] != hashlib.sha256(requests[c['receipt']].body).hexdigest() or c['state'] != 'answered':
            raise ValueError(f"DART-006B2 round 3 mismatch: {c['receipt']}")
        calls.append({k: c[k] for k in ('seq', 'receipt', 'request_hash', 'state', 'choice', 'confidence',
                                        'probabilities', 'started_kst', 'response')})
    content = {'note': 'DART-006B2 3회차 Decision 응답(구 30건 v2). DART-007C 비교의 v2 기준이다. 다시 호출하지 않는다.',
               'source': 'docs/evidence/dart006b2/outputs.json (main)', 'source_sha256': B2_EVIDENCE_SHA256,
               'prompt_version': PROMPT_VERSION, 'calls': calls}
    Path(target).write_bytes((json.dumps(content, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    return calls


def load_b2_round3(path=B2_ROUND3):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    requests = b2_requests()
    if data['source_sha256'] != B2_EVIDENCE_SHA256 or [c['receipt'] for c in data['calls']] != list(requests):
        raise ValueError('frozen B2 round 3 does not match the B2 requests')
    for c in data['calls']:
        if c['request_hash'] != hashlib.sha256(requests[c['receipt']].body).hexdigest():
            raise ValueError(f"frozen B2 round 3 request mismatch: {c['receipt']}")
    return {c['receipt']: c['response'] for c in data['calls']}


# --- evaluation (no thresholds) ---

def answers_of(requests, responses):
    out = {}
    for receipt, data in responses.items():
        try:
            out[receipt] = parse_decision(data, requests[receipt])
        except (InvalidAnswer, AttributeError, TypeError, ValueError, KeyError):
            pass
    return out


def distribution(answers, expected):
    dist = {kind: {o: {} for o in ('correct', 'incorrect')} for kind in ('confidence', 'chosen_probability')}
    for receipt, a in answers.items():
        outcome = 'correct' if a['choice'] == expected[receipt] else 'incorrect'
        for kind, value in (('confidence', a['confidence']), ('chosen_probability', a['probabilities'][a['choice']])):
            label = bin_label(value)
            dist[kind][outcome][label] = dist[kind][outcome].get(label, 0) + 1
    return dist


def batch_report(requests, responses, expected):
    result = evaluate(requests, responses, expected, UNSET_RULE)
    answers = answers_of(requests, responses)
    result['distribution'] = distribution(answers, expected)
    result['wrong'] = [{'receipt': r, 'expected': expected[r], 'choice': a['choice'], 'confidence': a['confidence'],
                        'probabilities': a['probabilities']}
                       for r, a in answers.items() if a['choice'] != expected[r]]
    return result


def compare(rows, requests=None, old_v2=None):
    """Batch metrics, the split of the new 24 by rule state and borderline, changed cases and same-request pairs."""
    requests = build_requests() if requests is None else requests
    old_v2 = load_b2_round3() if old_v2 is None else old_v2
    new_expected = {r: i['grade'] for r, i in ns.load_expected().items()}
    marks = ns.load_expected()
    old_expected = load_old_expected()
    calls = {b: {r: v['call'] for (bb, r), v in requests.items() if bb == b} for b in BATCHES}
    responses = {b: {} for b in BATCHES}
    for row in rows:
        if row.get('response') is not None and row['state'] == 'answered':
            data = row['response']
            responses[row['batch']][row['receipt']] = json.loads(data) if isinstance(data, str) else data
    old_v2_calls = b2_requests()
    batches = {
        'A': batch_report(calls['A'], responses['A'], new_expected),
        'B': batch_report(calls['B'], responses['B'], new_expected),
        'C': batch_report(calls['C'], responses['C'], old_expected),
        'B2_round3_v2_old': batch_report(old_v2_calls, old_v2, old_expected),
    }
    answers = {'A': answers_of(calls['A'], responses['A']), 'B': answers_of(calls['B'], responses['B']),
               'C': answers_of(calls['C'], responses['C']), 'old_v2': answers_of(old_v2_calls, old_v2)}

    def changes(before, after, expected):
        out = []
        for r in expected:
            if r in before and r in after:
                was, now = before[r]['choice'] == expected[r], after[r]['choice'] == expected[r]
                if was != now or before[r]['choice'] != after[r]['choice']:
                    out.append({'receipt': r, 'expected': expected[r], 'v2': before[r]['choice'],
                                'v3': after[r]['choice'],
                                'change': 'right_to_wrong' if was and not now else
                                          'wrong_to_right' if now and not was else 'wrong_to_wrong'})
        return out

    split = {}
    for key, pick in (('rule', lambda m: m['rule']), ('borderline', lambda m: 'borderline' if m['borderline']
                                                         else 'clear')):
        groups = {}
        for r, m in marks.items():
            groups.setdefault(pick(m), []).append(r)
        split[key] = {g: {'cases': len(rs),
                          'v2_agreed': sum(r in answers['A'] and answers['A'][r]['choice'] == new_expected[r]
                                           for r in rs),
                          'v3_agreed': sum(r in answers['B'] and answers['B'][r]['choice'] == new_expected[r]
                                           for r in rs)}
                      for g, rs in groups.items()}
    per_case = [{'seq': marks[r]['seq'], 'receipt': r, 'company': marks[r]['company'], 'expected': new_expected[r],
                 'rule': marks[r]['rule'], 'borderline': marks[r]['borderline'],
                 'types': requests[('B', r)]['types'],
                 'v2': answers['A'].get(r, {}).get('choice'), 'v3': answers['B'].get(r, {}).get('choice')}
                for r in marks]
    same = []
    for group, (v2_batch, v3_batch, v2_calls, v3_calls) in (
            ('new', ('A', 'B', calls['A'], calls['B'])), ('old', ('old_v2', 'C', old_v2_calls, calls['C']))):
        for r in v3_calls:
            if v2_calls[r].body == v3_calls[r].body:
                a, b = answers[v2_batch].get(r), answers[v3_batch].get(r)
                same.append({'group': group, 'receipt': r, 'v2': a, 'v3': b,
                             'identical_answer': a is not None and a == b})
    return {'batches': batches, 'split_new': split, 'per_case_new': per_case,
            'changed_new': changes(answers['A'], answers['B'], new_expected),
            'changed_old': changes(answers['old_v2'], answers['C'], old_expected),
            'same_request': same, 'review_rule': 'unset'}


# --- export, plan, CLI ---

def export(path, folder):
    """Inputs, Decision results and the comparison, without key, headers or auth data; LF and SHA-256 list."""
    data = report(path)
    requests = build_requests()
    groups = {'new': new_cases(), 'old': old_cases()}
    inputs = []
    for (batch, receipt), item in requests.items():
        case = groups[BATCHES[batch][0]][receipt]
        body = json.loads(item['call'].body)['questions']['importance']
        inputs.append({'batch': batch, 'seq': item['seq'], 'receipt': receipt, 'company': case['case']['company'],
                       'title': case['case']['title'], 'prompt_version': item['prompt_version'],
                       'types': item['types'], 'flags': case['flags'],
                       'request_sha256': hashlib.sha256(item['call'].body).hexdigest(),
                       'estimated_input': item['call'].estimated_input,
                       'input': decision_input(case['case'], case['summary'], case['numbers']),
                       'instructions': body['instructions']})
    rows = []
    for row in data['rows']:
        item = {k: row[k] for k in ('id', 'batch', 'seq', 'receipt', 'model', 'prompt_version', 'request_hash',
                                    'pacific_day', 'estimated_input', 'state', 'reason', 'http_status',
                                    'elapsed_ms', 'choice', 'confidence')}
        item.update(started_kst=kst(row['started']), usage=json.loads(row['usage']) if row['usage'] else None,
                    probabilities=json.loads(row['probabilities']) if row['probabilities'] else None,
                    tier_fields=json.loads(row['tier_fields']) if row['tier_fields'] else [],
                    response=json.loads(row['response']) if row['response'] else None)
        rows.append(item)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    content = json.dumps({'meta': {'source': DB_NAME + ' (opened read-only, mode=ro)',
                                   'runs': [dict(r, started_kst=kst(r['started'])) for r in data['runs']],
                                   'attempts': len(rows),
                                   'excluded': 'API key, request headers and authentication data are not '
                                               'stored in the DB and are not exported'},
                          'inputs': inputs, 'calls': rows, 'comparison': compare(data['rows'], requests)},
                         ensure_ascii=False, indent=2) + '\n'
    target = folder / 'outputs.json'
    target.write_bytes(content.encode('utf-8'))
    (folder / 'SHA256SUMS.txt').write_bytes(f'{file_hash(target)}  outputs.json\n'.encode('ascii'))
    return rows


def fixed_path():
    home_temp = Path.home() / 'AppData' / 'Local' / 'Temp'
    if os.name != 'nt' or test_directory().parent != home_temp.resolve():
        raise ValueError('Use the normal Windows user Temp directory for the fixed trial database')
    return test_directory() / DB_NAME


def plan():
    requests = build_requests()
    return {'calls': len(requests), 'cap': ATTEMPT_CAP, 'requests_sha256': requests_digest(requests),
            'batches': dict(Counter(b for b, _ in requests)),
            'same_as_v2': [r for (b, r) in requests if b == 'B' and requests[('B', r)]['call'] == requests[('A', r)]['call']],
            'max_estimated_input': max(v['call'].estimated_input for v in requests.values()),
            'requests': [{'batch': b, 'seq': v['seq'], 'receipt': r, 'types': v['types'],
                          'request_sha256': hashlib.sha256(v['call'].body).hexdigest(),
                          'estimated_input': v['call'].estimated_input} for (b, r), v in requests.items()]}


def main():
    parser = argparse.ArgumentParser(description='DART-007C Decision v2/v3 comparison')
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
        path = fixed_path()
        if args.command == 'report':
            data = report(path)
            for row in data['rows']:
                row.pop('response', None)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.command == 'export':
            export(path, args.folder)
            print('exported')
            return 0
        if not args.verified_free_unlinked:
            raise ValueError('Confirm the approved Free project, billing and current quota first')
        if not args.stored_key:
            raise ValueError('DART-007C reads the key only from the registered DPAPI store (--stored-key)')
        limits = Limits(*args.limits)
        requests = frozen_requests()
        key = load_key()
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', key):
            raise ValueError('Trial key missing or invalid')
        run_id = start_run(path, args.operator, 'stored-key', limits, time.time(), requests,
                           key_path=ns.recorded_key_path())
        status = run(path, run_id, limits, lambda url, body: _post(url, body, key), requests)
        rows = report(path)['rows']
        print(json.dumps({'status': status, 'project': PROJECT, 'attempts': len(rows),
                          'states': {s: sum(r['state'] == s for r in rows) for s in {r['state'] for r in rows}}},
                         indent=2))
        return 0 if status == 'all_attempted' else 2
    except FileNotFoundError:
        parser.exit(2, 'error: key_registered=false (register with: python -m dart_v2.trial_key register)\n')
    except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
        parser.exit(2, f'error: {type(exc).__name__}\n')
    finally:
        os.environ.pop(KEY_ENV, None)


if __name__ == '__main__':
    raise SystemExit(main())
