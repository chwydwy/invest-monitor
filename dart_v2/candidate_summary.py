"""DART-006B1: one Flash-Lite summary attempt for each of the 22 fixed DART-006 candidates.

Reuses the DART-005 prompt (dart005-summary-v1), key store and response checks. No Decision calls.
B1 is complete and its database is only read. The DART-006B2 supplement (stage b1s) calls #16 once
with a 2,048-token output limit into its own database. Both stages are complete and refused since DART-007B1.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from zoneinfo import ZoneInfo

from .gemini_budget import Ledger, Limits, minute_wait, pacific_day
from .gemini_contract import FLASH, Response, flash_call
from .gemini_trial import ENDPOINTS, KEY_ENV, _classify, _post
from .importance_eval import INPUTS, load_inputs
from .number_trace import trace
from .replay import checked_db, test_directory
from .summary_eval import PROMPT_VERSION, digest, format_ok, prompt_for
from .summary_trial import PROJECT, STOP_REASONS, answer_text, response_service_tier
from .trial_key import load_key


@dataclass(frozen=True)
class Spec:
    stage: str
    db_name: str
    cap: int
    max_output_tokens: int
    receipts: tuple | None  # None: all 22 candidates
    requests_hash: str
    note: str
    runnable: bool


B1 = Spec('b1', 'dart-006b1-flash.sqlite3', 22, 1024, None,
          'bac4830d9187eae943b26c664749e689c51eef9698bf67d6b80e0d9fbd7bcf0d', '', runnable=False)
B1S = Spec('b1s', 'dart-006b1s-flash.sqlite3', 1, 2048, ('20260326000976',),
           'bc5ee2f2a1301e795208f3074cacdeca706e6176b8f6e7711df83469dd2dae53',
           'DART-006B2 supplement for #16: output limit 2048 differs from DART-005 and B1 (1024)', runnable=False)
SPECS = {spec.stage: spec for spec in (B1, B1S)}
DB_NAME = B1.db_name
FORBIDDEN_DB_NAMES = {'dart-005-quality.sqlite3', 'dart-005a-live.sqlite3'}
MAX_ATTEMPTS = B1.cap
MIN_INTERVAL = 15.0
ACCEPTED_TIERS = {'standard', 'unspecified', 'service_tier_unspecified'}
REQUESTS_HASH = B1.requests_hash
OPERATORS = ('claude-code', 'user')
KST = ZoneInfo('Asia/Seoul')
TABLE = 'dart006b1_summary'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart006b1_summary (
    seq INTEGER NOT NULL UNIQUE, receipt TEXT PRIMARY KEY, model TEXT NOT NULL, input_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL, request_hash TEXT NOT NULL, run_id INTEGER NOT NULL,
    started REAL NOT NULL, pacific_day TEXT NOT NULL, estimated_input INTEGER NOT NULL,
    state TEXT NOT NULL, reason TEXT, http_status INTEGER, finish_reason TEXT, service_tier TEXT,
    elapsed_ms INTEGER, actual_input INTEGER, usage TEXT, output TEXT
)
'''
RUN_SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart006b1_run (
    id INTEGER PRIMARY KEY, started REAL NOT NULL, operator TEXT NOT NULL, key_source TEXT NOT NULL,
    project TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL, attempt_cap INTEGER NOT NULL,
    min_interval REAL NOT NULL, limits TEXT NOT NULL, inputs_sha256 TEXT NOT NULL, requests_sha256 TEXT NOT NULL,
    stage TEXT, max_output_tokens INTEGER, note TEXT
)
'''


def request(case, spec=B1):
    return flash_call(prompt_for(case), max_output_tokens=spec.max_output_tokens)


def positions():
    return {receipt: seq for seq, receipt in enumerate(load_inputs(), 1)}


def frozen_cases(spec=B1):
    """The fixed inputs of this stage in table order (#1-#22), with their frozen Flash-Lite requests."""
    cases = list(load_inputs().values())
    if len(cases) != 22 or PROMPT_VERSION != 'dart005-summary-v1':
        raise ValueError('DART-006B1 inputs or prompt differ from the approved task')
    if spec.receipts is not None:
        cases = [case for case in cases if case['receipt'] in spec.receipts]
    joined = '|'.join(hashlib.sha256(request(case, spec).body).hexdigest() for case in cases)
    if len(cases) != len(spec.receipts or cases) or digest(joined) != spec.requests_hash:
        raise ValueError(f'DART-006 {spec.stage} requests differ from the approved requests')
    return {case['receipt']: case for case in cases}


def inputs_file_hash(path=INPUTS):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tables(db):
    db.execute(SCHEMA)
    db.execute(RUN_SCHEMA)


def checked(path):
    path, exists = checked_db(path)
    if path.name in FORBIDDEN_DB_NAMES:
        raise ValueError('DART-005 trial databases must not be used')
    return path, exists


def start_run(path, operator, key_source, limits, now, spec=B1):
    if operator not in OPERATORS or key_source not in ('stored-key', 'environment', 'mock'):
        raise ValueError('Record who runs the trial and where the key comes from')
    checked(path)
    with Ledger(path).write() as db:
        tables(db)
        cursor = db.execute('''INSERT INTO dart006b1_run (started, operator, key_source, project, model,
            prompt_version, attempt_cap, min_interval, limits, inputs_sha256, requests_sha256,
            stage, max_output_tokens, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                            (now, operator, key_source, PROJECT, FLASH, PROMPT_VERSION, spec.cap,
                             MIN_INTERVAL, json.dumps([limits.rpm, limits.tpm, limits.rpd]),
                             inputs_file_hash(), spec.requests_hash, spec.stage, spec.max_output_tokens,
                             spec.note))
        return cursor.lastrowid


def report(path):
    path, exists = checked(path)
    if not exists:
        return {'runs': [], 'rows': []}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute('SELECT 1 FROM sqlite_master WHERE name=? AND type=?', (TABLE, 'table')).fetchone():
            raise ValueError('This is not a DART-006B1 database')
        return {'runs': [dict(r) for r in db.execute('SELECT * FROM dart006b1_run ORDER BY id')],
                'rows': [dict(r) for r in db.execute(f'SELECT * FROM {TABLE} ORDER BY seq')]}


def reserve(path, run_id, seq, case, call, limits, now, spec=B1):
    with Ledger(path).write() as db:
        tables(db)
        if db.execute(f"SELECT 1 FROM {TABLE} WHERE state IN ('reserved','stopped')").fetchone():
            return 'previous_stop_or_uncertain'
        last_two = [r[0] for r in db.execute(f'SELECT state FROM {TABLE} ORDER BY seq DESC LIMIT 2')]
        if last_two == ['held', 'held']:
            return 'consecutive_held'
        if db.execute(f'SELECT 1 FROM {TABLE} WHERE receipt=?', (case['receipt'],)).fetchone():
            return 'already_reserved'
        if db.execute(f'SELECT COUNT(*) FROM {TABLE}').fetchone()[0] >= spec.cap:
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
        db.execute(f'''INSERT INTO {TABLE} (seq,receipt,model,input_hash,prompt_version,request_hash,run_id,
            started,pacific_day,estimated_input,state) VALUES(?,?,?,?,?,?,?,?,?,?,'reserved')''',
                   (seq, case['receipt'], call.model, case['input_sha256'], PROMPT_VERSION,
                    hashlib.sha256(call.body).hexdigest(), run_id, now, day, call.estimated_input))
    return None


def attempt(path, run_id, seq, receipt, call, limits, transport, *, clock=time.time, redact=lambda t: t,
            spec=B1):
    checked(path)
    case = frozen_cases(spec).get(receipt)
    if case is None or call.model != FLASH or call != request(case, spec):
        raise ValueError('Only the fixed candidates and their frozen Flash-Lite requests are allowed')
    if stop := reserve(path, run_id, seq, case, call, limits, clock(), spec):
        return stop
    start = time.monotonic()
    http_status = finish = output = tier = None
    tokens = {}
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
        finish, tokens = result.finish_reason, result.usage or {}
        output = answer_text(response) if http_status == 200 else None
        if output is not None:
            output = redact(output)
        reason = result.reason
        tier = response_service_tier(response.data)
        if reason in STOP_REASONS or http_status in (401, 402, 403, 429):
            state = 'stopped'
        elif http_status == 200 and tier not in ACCEPTED_TIERS:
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
            elapsed_ms=?,actual_input=?,usage=?,output=? WHERE receipt=? AND state='reserved' ''',
                   (state, reason, http_status, finish, tier, elapsed, tokens.get('input'),
                    json.dumps(tokens), output, receipt))
    return state


def run(path, run_id, limits, transport, *, clock=time.time, sleep=time.sleep, redact=lambda t: t, spec=B1):
    first = True
    seqs = positions()
    for receipt, case in frozen_cases(spec).items():
        if not first:
            sleep(MIN_INTERVAL + 0.5)
        status = attempt(path, run_id, seqs[receipt], receipt, request(case, spec), limits, transport,
                         clock=clock, redact=redact, spec=spec)
        if status == 'already_reserved':
            continue
        first = False
        if status not in ('summarized', 'held'):
            return status
    rows = report(path)['rows']
    if [r['state'] for r in rows[-2:]] == ['held', 'held'] and len(rows) < spec.cap:
        return 'consecutive_held'
    return 'all_attempted'


def kst(epoch):
    return datetime.fromtimestamp(epoch, KST).isoformat(timespec='milliseconds')


def export(path, folder, spec=B1):
    """Write outputs (no key, headers or auth data) and number traces with LF endings and a SHA-256 list."""
    data = report(path)
    cases = frozen_cases(spec)
    outputs = []
    for row in data['rows']:
        case = cases[row['receipt']]
        item = {key: row[key] for key in ('seq', 'receipt', 'model', 'prompt_version', 'state', 'reason',
                                          'http_status', 'finish_reason', 'service_tier', 'elapsed_ms',
                                          'pacific_day', 'estimated_input')}
        item.update(company=case['company'], title=case['title'], input_sha256=row['input_hash'],
                    request_sha256=row['request_hash'], started_kst=kst(row['started']),
                    usage=json.loads(row['usage']) if row['usage'] else None, output=row['output'],
                    output_sha256=digest(row['output']) if row['output'] else None,
                    trace=trace(row['output'], case['input']) if row['output'] else None)
        outputs.append(item)
    runs = [dict(r, started_kst=kst(r['started'])) for r in data['runs']]
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    content = json.dumps({'meta': {'source': spec.db_name + ' (opened read-only, mode=ro)', 'runs': runs,
                                   'attempts': len(outputs), 'max_output_tokens': spec.max_output_tokens,
                                   'excluded': 'API key, request headers and authentication data are not '
                                               'stored in the DB and are not exported'},
                          'outputs': outputs}, ensure_ascii=False, indent=2) + '\n'
    target = folder / 'outputs.json'
    target.write_bytes(content.encode('utf-8'))
    sums = f'{hashlib.sha256(target.read_bytes()).hexdigest()}  outputs.json\n'
    (folder / 'SHA256SUMS.txt').write_bytes(sums.encode('ascii'))
    return outputs


def fixed_path(spec=B1):
    home_temp = Path.home() / 'AppData' / 'Local' / 'Temp'
    if os.name != 'nt' or test_directory().parent != home_temp.resolve():
        raise ValueError('Use the normal Windows user Temp directory for the fixed trial database')
    return test_directory() / spec.db_name


def plan(spec=B1):
    """Call-free preview: order, request hashes and the planning estimate of each request."""
    seqs = positions()
    return [{'seq': seqs[r], 'receipt': r, 'company': c['company'], 'input_chars': len(c['input']),
             'max_output_tokens': spec.max_output_tokens,
             'request_sha256': hashlib.sha256(request(c, spec).body).hexdigest(),
             'estimated_input': request(c, spec).estimated_input}
            for r, c in frozen_cases(spec).items()]


def main():
    parser = argparse.ArgumentParser(description='DART-006B1 candidate Flash-Lite summaries')
    parser.add_argument('--stage', choices=sorted(SPECS), default='b1')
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
    spec = SPECS[args.stage]
    try:
        if args.command == 'plan':
            print(json.dumps(plan(spec), ensure_ascii=False, indent=2))
            return 0
        path = fixed_path(spec)
        if args.command == 'report':
            data = report(path)
            for row in data['rows']:
                row.pop('output', None)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.command == 'export':
            export(path, args.folder, spec)
            print('exported')
            return 0
        if not spec.runnable:
            raise ValueError(f'Stage {spec.stage} is complete; its database is read-only')
        if not args.verified_free_unlinked:
            raise ValueError('Confirm the approved Free project, billing and current quota first')
        if not args.stored_key:
            raise ValueError('DART-006B1 reads the key only from the registered DPAPI store (--stored-key)')
        limits = Limits(*args.limits)
        frozen_cases(spec)
        key = load_key()
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', key):
            raise ValueError('Trial key missing or invalid')
        run_id = start_run(path, args.operator, 'stored-key', limits, time.time(), spec)
        status = run(path, run_id, limits, lambda url, body: _post(url, body, key),
                     redact=lambda text: text.replace(key, '[REDACTED]'), spec=spec)
        rows = report(path)['rows']
        print(json.dumps({'status': status, 'project': PROJECT, 'stage': spec.stage, 'attempts': len(rows),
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
