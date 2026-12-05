"""DART-006B2: Gemini Decision importance calls, 30 cases x 3 rounds, one attempt each (no retries).

Rounds: every case once in B2 order (DART-005 8, then candidates #1-22), then again, three times.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from zoneinfo import ZoneInfo

from .gemini_budget import Ledger, Limits, minute_wait, pacific_day
from .gemini_contract import DECISION, Response, usage
from .gemini_trial import ENDPOINTS, KEY_ENV, _classify, _post
from .importance_eval import (CANDIDATE_SUMMARIES, INPUTS, PROMPT_VERSION, SUMMARIES, b2_cases, b2_requests,
                              decision_input, digest)
from .replay import checked_db, test_directory
from .summary_trial import PROJECT, STOP_REASONS
from .trial_key import load_key


DB_NAME = 'dart-006b2-decision.sqlite3'
FORBIDDEN_DB_NAMES = {'dart-005-quality.sqlite3', 'dart-005a-live.sqlite3', 'dart-006b1-flash.sqlite3',
                      'dart-006b1s-flash.sqlite3'}
ROUNDS = 3
ATTEMPT_CAP = 100
MIN_INTERVAL = 10.0
# Pinned after the #16 supplement so that every Decision request is frozen before the first call.
REQUESTS_HASH = 'fa8c951177e0c13757d353a8c35afbb1821c94486d4c541305d8dfc3d174f692'
OPERATORS = ('claude-code', 'user')
KST = ZoneInfo('Asia/Seoul')
TABLE = 'dart006b2_decision'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart006b2_decision (
    id INTEGER PRIMARY KEY, round INTEGER NOT NULL, seq INTEGER NOT NULL, receipt TEXT NOT NULL,
    model TEXT NOT NULL, prompt_version TEXT NOT NULL, request_hash TEXT NOT NULL, run_id INTEGER NOT NULL,
    started REAL NOT NULL, pacific_day TEXT NOT NULL, estimated_input INTEGER NOT NULL,
    state TEXT NOT NULL, reason TEXT, http_status INTEGER, elapsed_ms INTEGER, usage TEXT,
    choice TEXT, confidence REAL, probabilities TEXT, tier_fields TEXT, response TEXT,
    UNIQUE (round, receipt)
)
'''
RUN_SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart006b2_run (
    id INTEGER PRIMARY KEY, started REAL NOT NULL, operator TEXT NOT NULL, key_source TEXT NOT NULL,
    project TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL, attempt_cap INTEGER NOT NULL,
    rounds INTEGER NOT NULL, cases INTEGER NOT NULL, min_interval REAL NOT NULL, limits TEXT NOT NULL,
    inputs_sha256 TEXT NOT NULL, summaries_sha256 TEXT NOT NULL, candidate_summaries_sha256 TEXT NOT NULL,
    requests_sha256 TEXT NOT NULL
)
'''


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def requests_digest(requests):
    return digest('|'.join(f'{r}:{hashlib.sha256(call.body).hexdigest()}' for r, call in requests.items()))


def frozen_requests(pinned=None):
    """B2 requests in order. Refuses to run until the request bundle is pinned and unchanged."""
    pinned = REQUESTS_HASH if pinned is None else pinned
    requests = b2_requests()
    if PROMPT_VERSION != 'dart006-decision-v2' or any(call.model != DECISION for call in requests.values()):
        raise ValueError('DART-006B2 prompt or model differs from the approved task')
    if pinned is None or requests_digest(requests) != pinned:
        raise ValueError('DART-006B2 requests are not pinned or differ from the pinned requests')
    return requests


def checked(path):
    path, exists = checked_db(path)
    if path.name in FORBIDDEN_DB_NAMES:
        raise ValueError('Earlier trial databases must not be used')
    return path, exists


def tables(db):
    db.execute(SCHEMA)
    db.execute(RUN_SCHEMA)


def start_run(path, operator, key_source, limits, now, requests):
    if operator not in OPERATORS or key_source not in ('stored-key', 'mock'):
        raise ValueError('Record who runs the trial and where the key comes from')
    checked(path)
    with Ledger(path).write() as db:
        tables(db)
        cursor = db.execute('''INSERT INTO dart006b2_run (started, operator, key_source, project, model,
            prompt_version, attempt_cap, rounds, cases, min_interval, limits, inputs_sha256, summaries_sha256,
            candidate_summaries_sha256, requests_sha256) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                            (now, operator, key_source, PROJECT, DECISION, PROMPT_VERSION, ATTEMPT_CAP, ROUNDS,
                             len(requests), MIN_INTERVAL, json.dumps([limits.rpm, limits.tpm, limits.rpd]),
                             file_hash(INPUTS), file_hash(SUMMARIES), file_hash(CANDIDATE_SUMMARIES),
                             requests_digest(requests)))
        return cursor.lastrowid


def report(path):
    path, exists = checked(path)
    if not exists:
        return {'runs': [], 'rows': []}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute('SELECT 1 FROM sqlite_master WHERE name=? AND type=?', (TABLE, 'table')).fetchone():
            raise ValueError('This is not the DART-006B2 database')
        return {'runs': [dict(r) for r in db.execute('SELECT * FROM dart006b2_run ORDER BY id')],
                'rows': [dict(r) for r in db.execute(f'SELECT * FROM {TABLE} ORDER BY id')]}


def reserve(path, run_id, round_, seq, receipt, call, limits, now):
    with Ledger(path).write() as db:
        tables(db)
        if db.execute(f"SELECT 1 FROM {TABLE} WHERE state IN ('reserved','stopped')").fetchone():
            return 'previous_stop_or_uncertain'
        last_two = [r[0] for r in db.execute(f'SELECT state FROM {TABLE} ORDER BY id DESC LIMIT 2')]
        if last_two == ['invalid', 'invalid']:
            return 'consecutive_invalid'
        if db.execute(f'SELECT 1 FROM {TABLE} WHERE round=? AND receipt=?', (round_, receipt)).fetchone():
            return 'already_reserved'
        if db.execute(f'SELECT COUNT(*) FROM {TABLE}').fetchone()[0] >= ATTEMPT_CAP:
            return 'trial_cap'
        last = db.execute(f'SELECT MAX(started) FROM {TABLE}').fetchone()[0]
        if last is not None and now - last < MIN_INTERVAL:
            return 'interval'
        day, _ = pacific_day(now)
        if db.execute(f'SELECT COUNT(*) FROM {TABLE} WHERE pacific_day=?', (day,)).fetchone()[0] >= limits.rpd:
            return 'local_rpd'
        window = db.execute(f'''SELECT started, estimated_input FROM {TABLE} WHERE started>? ORDER BY started''',
                            (now - 60,)).fetchall()
        if call.estimated_input > limits.tpm or minute_wait(window, call.estimated_input, limits, now) > now:
            return 'local_rpm_or_tpm'
        db.execute(f'''INSERT INTO {TABLE} (round,seq,receipt,model,prompt_version,request_hash,run_id,started,
            pacific_day,estimated_input,state) VALUES(?,?,?,?,?,?,?,?,?,?,'reserved')''',
                   (round_, seq, receipt, call.model, PROMPT_VERSION, hashlib.sha256(call.body).hexdigest(),
                    run_id, now, day, call.estimated_input))
    return None


def tier_fields(data, prefix=''):
    """Paths of any response field whose name mentions a tier (Decision has none on record)."""
    found = []
    if isinstance(data, dict):
        for key, value in data.items():
            path = f'{prefix}.{key}' if prefix else str(key)
            if 'tier' in str(key).lower():
                found.append(f'{path}={value!r}'[:120])
            found += tier_fields(value, path)
    elif isinstance(data, list):
        for index, value in enumerate(data):
            found += tier_fields(value, f'{prefix}[{index}]')
    return found


def attempt(path, run_id, round_, seq, receipt, call, limits, transport, requests, *, clock=time.time):
    checked(path)
    if requests.get(receipt) != call or call.model != DECISION or round_ not in range(1, ROUNDS + 1):
        raise ValueError('Only the pinned Decision requests and approved rounds are allowed')
    if stop := reserve(path, run_id, round_, seq, receipt, call, limits, clock()):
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
        if reason in STOP_REASONS or http_status in (401, 402, 403, 429):
            state = 'stopped'
        elif http_status != 200:
            state = 'stopped'  # transient or unknown provider errors are not retried automatically
        elif tokens.get('output', 0) != 0:
            state, reason = 'stopped', 'output_tokens'
        elif result.state == 'complete':
            state, reason, answer = 'answered', 'ok', result.value
        else:
            state = 'invalid'
    elapsed = round((time.monotonic() - start) * 1000)
    with Ledger(path).write() as db:
        db.execute(f'''UPDATE {TABLE} SET state=?,reason=?,http_status=?,elapsed_ms=?,usage=?,choice=?,
            confidence=?,probabilities=?,tier_fields=?,response=? WHERE round=? AND receipt=? AND state='reserved' ''',
                   (state, reason, http_status, elapsed, json.dumps(tokens),
                    answer and answer['choice'], answer and answer['confidence'],
                    answer and json.dumps(answer['probabilities']), json.dumps(tiers),
                    None if data is None else json.dumps(data, ensure_ascii=False), round_, receipt))
    return state


def run(path, run_id, limits, transport, requests, *, clock=time.time, sleep=time.sleep):
    first = True
    for round_ in range(1, ROUNDS + 1):
        for seq, (receipt, call) in enumerate(requests.items(), 1):
            if not first:
                sleep(MIN_INTERVAL + 0.5)
            status = attempt(path, run_id, round_, seq, receipt, call, limits, transport, requests, clock=clock)
            if status == 'already_reserved':
                continue
            first = False
            if status not in ('answered', 'invalid'):
                return status
    return 'all_attempted'


def kst(epoch):
    return datetime.fromtimestamp(epoch, KST).isoformat(timespec='milliseconds')


def export(path, folder):
    """Decision results and the exact inputs, without key, headers or auth data; LF endings and SHA-256 list."""
    data = report(path)
    cases = b2_cases()
    requests = b2_requests(cases)
    inputs = [{'seq': seq, 'receipt': r, 'company': item['case']['company'], 'title': item['case']['title'],
               'origin': item['origin'], 'flags': item['flags'],
               'request_sha256': hashlib.sha256(requests[r].body).hexdigest(),
               'estimated_input': requests[r].estimated_input,
               'input': decision_input(item['case'], item['summary'], item['numbers'])}
              for seq, (r, item) in enumerate(cases.items(), 1)]
    rows = []
    for row in data['rows']:
        item = {k: row[k] for k in ('id', 'round', 'seq', 'receipt', 'model', 'prompt_version', 'request_hash',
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
                          'inputs': inputs, 'calls': rows}, ensure_ascii=False, indent=2) + '\n'
    target = folder / 'outputs.json'
    target.write_bytes(content.encode('utf-8'))
    (folder / 'SHA256SUMS.txt').write_bytes(
        f'{hashlib.sha256(target.read_bytes()).hexdigest()}  outputs.json\n'.encode('ascii'))
    return rows


def fixed_path():
    home_temp = Path.home() / 'AppData' / 'Local' / 'Temp'
    if os.name != 'nt' or test_directory().parent != home_temp.resolve():
        raise ValueError('Use the normal Windows user Temp directory for the fixed trial database')
    return test_directory() / DB_NAME


def plan():
    """Call-free preview of the B2 order, request hashes, planning estimates and the bundle digest."""
    cases = b2_cases()
    requests = b2_requests(cases)
    return {'cases': len(requests), 'rounds': ROUNDS, 'calls': len(requests) * ROUNDS, 'cap': ATTEMPT_CAP,
            'requests_sha256': requests_digest(requests),
            'requests': [{'seq': seq, 'receipt': r, 'company': cases[r]['case']['company'],
                          'origin': cases[r]['origin'], 'flags': cases[r]['flags'],
                          'request_sha256': hashlib.sha256(call.body).hexdigest(),
                          'estimated_input': call.estimated_input}
                         for seq, (r, call) in enumerate(requests.items(), 1)]}


def main():
    parser = argparse.ArgumentParser(description='DART-006B2 Decision importance trial')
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
            raise ValueError('DART-006B2 reads the key only from the registered DPAPI store (--stored-key)')
        limits = Limits(*args.limits)
        requests = frozen_requests()
        key = load_key()
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', key):
            raise ValueError('Trial key missing or invalid')
        run_id = start_run(path, args.operator, 'stored-key', limits, time.time(), requests)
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
