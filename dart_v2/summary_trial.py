"""One-attempt Flash-Lite evaluation of the approved DART-005 corpus."""

import argparse
import getpass
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import warnings
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError

from .gemini_budget import Ledger, Limits, minute_wait, pacific_day
from .gemini_contract import FLASH, Response
from .gemini_trial import ENDPOINTS, KEY_ENV, _classify, _post
from .replay import checked_db, test_directory
from .summary_eval import PROMPT_VERSION, digest, flash_input, format_ok, load_cases, score
from .trial_key import load_key


PROJECT = 'gen-lang-client-0052485930'
DB_NAME = 'dart-005-quality.sqlite3'
CORPUS_HASH = 'e2ca2d98d9a98c2d67eceb0b3943691bf4a9490223956076a81ea9fe2d9aab26'
REQUESTS_HASH = 'f8f9231e982d1a6f86862438c667555db061e3fd34d6649ead33ff70bdfe18b2'
MAX_ATTEMPTS = 8
FIRST_RECEIPT = '20260609900839'
FIRST_OUTPUT_HASH = '8dc613c6ef56f949941da135c0c195f7a299fb52803b3da701d8930897b691ac'
TABLE = 'dart005_quality'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart005_quality (
    receipt TEXT PRIMARY KEY, model TEXT NOT NULL, input_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL, request_hash TEXT NOT NULL,
    started REAL NOT NULL, pacific_day TEXT NOT NULL, estimated_input INTEGER NOT NULL,
    state TEXT NOT NULL, reason TEXT, http_status INTEGER, finish_reason TEXT, service_tier TEXT,
    elapsed_ms INTEGER, actual_input INTEGER, usage TEXT, output TEXT, review TEXT
)
'''
RESUME_SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart005_resume (
    receipt TEXT PRIMARY KEY REFERENCES dart005_quality(receipt), approved_at REAL NOT NULL,
    request_hash TEXT NOT NULL, output_hash TEXT NOT NULL, reason TEXT NOT NULL
)
'''
STOP_REASONS = {
    'authentication', 'permission', 'model_or_endpoint_unavailable',
    'provider_daily_quota', 'provider_rate_limit', 'request_or_configuration',
}
STANDARD_TIERS = {'standard', 'unspecified', 'service_tier_unspecified'}


def response_service_tier(data):
    metadata = data.get('usageMetadata') if isinstance(data, dict) else None
    if not isinstance(metadata, dict) or metadata.get('serviceTier') is None:
        return None
    raw = metadata['serviceTier']
    tier = raw.casefold() if isinstance(raw, str) else None
    return tier if tier in STANDARD_TIERS | {'flex', 'priority'} else 'unknown'


def frozen_cases():
    cases = load_cases()
    if len(cases) != MAX_ATTEMPTS or digest(json.dumps(
            cases, ensure_ascii=False, sort_keys=True, separators=(',', ':'))) != CORPUS_HASH:
        raise ValueError('DART-005 corpus differs from the approved fixture')
    requests = '|'.join(hashlib.sha256(flash_input(case).body).hexdigest() for case in cases)
    if PROMPT_VERSION != 'dart005-summary-v1' or digest(requests) != REQUESTS_HASH:
        raise ValueError('DART-005 prompts differ from the approved requests')
    return {case['receipt']: case for case in cases}


def report(path):
    path, exists = checked_db(path)
    if not exists:
        return []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute('SELECT 1 FROM sqlite_master WHERE name=? AND type=?', (TABLE, 'table')).fetchone():
            raise ValueError('This is not the DART-005 quality database')
        return [dict(row) for row in db.execute('SELECT * FROM dart005_quality ORDER BY rowid')]


def approve_known_stop(path, now):
    path, exists = checked_db(path)
    if not exists:
        raise ValueError('Original DART-005 trial database is required')
    case = frozen_cases()[FIRST_RECEIPT]
    request_hash = hashlib.sha256(flash_input(case).body).hexdigest()
    with Ledger(path).write() as db:
        row = db.execute('SELECT * FROM dart005_quality ORDER BY rowid LIMIT 1').fetchone()
        if (row is None or (row['receipt'], row['model'], row['http_status'], row['finish_reason'],
                            row['state'], row['reason']) != (FIRST_RECEIPT, FLASH, 200, 'STOP',
                                                           'stopped', 'unexpected_service_tier') or
                ('service_tier' in row.keys() and row['service_tier'] is not None) or
                row['request_hash'] != request_hash or row['input_hash'] != case['input_sha256'] or
                row['prompt_version'] != PROMPT_VERSION or not format_ok(row['output']) or
                digest(row['output']) != FIRST_OUTPUT_HASH):
            raise ValueError('Original response does not match the authorized DART-005 resume')
        db.execute(RESUME_SCHEMA)
        db.execute('INSERT INTO dart005_resume VALUES (?,?,?,?,?) ON CONFLICT(receipt) DO NOTHING',
                   (FIRST_RECEIPT, now, request_hash, FIRST_OUTPUT_HASH, 'reviewed_legacy_service_tier_stop'))


def reserve(path, case, call, limits, now):
    with Ledger(path).write() as db:
        db.execute(SCHEMA)
        if 'service_tier' not in {row[1] for row in db.execute('PRAGMA table_info(dart005_quality)')}:
            db.execute('ALTER TABLE dart005_quality ADD COLUMN service_tier TEXT')
        db.execute(RESUME_SCHEMA)
        if db.execute('''SELECT 1 FROM dart005_quality q WHERE q.state='reserved' OR
            (q.state='stopped' AND NOT EXISTS (SELECT 1 FROM dart005_resume r
              WHERE r.receipt=q.receipt AND q.receipt=? AND q.reason='unexpected_service_tier'
              AND q.http_status=200 AND q.finish_reason='STOP' AND q.service_tier IS NULL
              AND q.request_hash=r.request_hash))''', (FIRST_RECEIPT,)).fetchone():
            return 'previous_stop_or_uncertain'
        if db.execute('SELECT 1 FROM dart005_quality WHERE receipt=?', (case['receipt'],)).fetchone():
            return 'already_reserved'
        if db.execute('SELECT COUNT(*) FROM dart005_quality').fetchone()[0] >= MAX_ATTEMPTS:
            return 'trial_cap'
        day, _ = pacific_day(now)
        if db.execute('SELECT COUNT(*) FROM dart005_quality WHERE pacific_day=?', (day,)).fetchone()[0] >= limits.rpd:
            return 'local_rpd'
        window = db.execute('''SELECT started, MAX(estimated_input, COALESCE(actual_input,0))
            FROM dart005_quality WHERE started>? ORDER BY started''', (now - 60,)).fetchall()
        if (call.estimated_input > limits.tpm or
                minute_wait(window, call.estimated_input, limits, now) > now):
            return 'local_rpm_or_tpm'
        db.execute('''INSERT INTO dart005_quality
            (receipt,model,input_hash,prompt_version,request_hash,started,pacific_day,estimated_input,state)
            VALUES(?,?,?,?,?,?,?,?,'reserved')''',
                   (case['receipt'], call.model, case['input_sha256'], PROMPT_VERSION,
                    hashlib.sha256(call.body).hexdigest(), now, day, call.estimated_input))
    return None


def answer_text(response):
    data = response.data
    candidates = data.get('candidates') if isinstance(data, dict) else None
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        return None
    content = candidates[0].get('content')
    parts = content.get('parts') if isinstance(content, dict) else None
    if not isinstance(parts, list):
        return None
    return ''.join(p['text'] for p in parts if isinstance(p, dict) and
                   not p.get('thought') and isinstance(p.get('text'), str)).strip() or None


def attempt(path, receipt, call, limits, transport, *, clock=time.time, redact=lambda text: text):
    case = frozen_cases().get(receipt)
    if case is None or call.model != FLASH or call != flash_input(case):
        raise ValueError('Only approved receipts and their frozen Flash-Lite requests are allowed')
    if stop := reserve(path, case, call, limits, clock()):
        return stop
    start = time.monotonic()
    http_status = finish = output = tier = None
    tokens = {}
    try:
        response = transport(ENDPOINTS[FLASH], call.body)
    except (URLError, OSError, HTTPException) as exc:
        timeout = isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError)
        state, reason = 'held', 'timeout' if timeout else 'network_error'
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
        if tier is not None and tier not in STANDARD_TIERS:
            state, reason = 'stopped', 'unexpected_service_tier'
        elif reason in STOP_REASONS or http_status in (401, 402, 403, 429):
            state = 'stopped'
        elif result.state != 'complete':
            state = 'held'
        elif not format_ok(output):
            state, reason = 'held', 'output_format'
        else:
            state, reason = 'needs_review', 'shape_valid'
    elapsed = round((time.monotonic() - start) * 1000)
    with Ledger(path).write() as db:
        db.execute('''UPDATE dart005_quality SET state=?,reason=?,http_status=?,finish_reason=?,service_tier=?,
            elapsed_ms=?,actual_input=?,usage=?,output=? WHERE receipt=? AND state='reserved' ''',
                   (state, reason, http_status, finish, tier, elapsed, tokens.get('input'),
                    json.dumps(tokens), output, receipt))
    return state


def run(path, limits, transport, *, clock=time.time, redact=lambda text: text):
    for receipt, case in frozen_cases().items():
        status = attempt(path, receipt, flash_input(case), limits, transport, clock=clock, redact=redact)
        if status not in ('needs_review', 'held', 'already_reserved'):
            return status
    return 'all_attempted'


def save_review(path, receipt, observations, unsupported):
    case = frozen_cases().get(receipt)
    if case is None:
        raise ValueError('Unknown receipt')
    path, exists = checked_db(path)
    if not exists:
        raise ValueError('No DART-005 trial result to review')
    with Ledger(path).write() as db:
        row = db.execute('SELECT output,state,review FROM dart005_quality WHERE receipt=?', (receipt,)).fetchone()
        if row is None or row['state'] != 'needs_review' or row['review'] is not None:
            raise ValueError('Only the first review of a valid response can be recorded')
        result = score(case, row['output'], observations, unsupported, source='flash_lite')
        review = dict(assessment=result, observations=observations, unsupported=unsupported)
        db.execute('UPDATE dart005_quality SET state=?,review=? WHERE receipt=?',
                   (result['status'], json.dumps(review, ensure_ascii=False), receipt))
    return result


def fixed_path():
    home_temp = Path.home() / 'AppData' / 'Local' / 'Temp'
    if os.name != 'nt' or test_directory().parent != home_temp.resolve():
        raise ValueError('Use the normal Windows user Temp directory for the fixed trial database')
    return test_directory() / DB_NAME


def main():
    parser = argparse.ArgumentParser(description='DART-005 fixed corpus quality trial')
    commands = parser.add_subparsers(dest='command', required=True)
    execute = commands.add_parser('run')
    execute.add_argument('--verified-free-unlinked', action='store_true')
    execute.add_argument('--limits', nargs=3, type=int, required=True, metavar=('RPM', 'TPM', 'RPD'))
    execute.add_argument('--prompt-key', action='store_true', help='Read the test key from a hidden terminal prompt')
    execute.add_argument('--stored-key', action='store_true', help='Read the pi5dart key from Windows DPAPI')
    execute.add_argument('--resume-known-stop', action='store_true', help='Resume the single approved legacy stop')
    commands.add_parser('report')
    review = commands.add_parser('review')
    review.add_argument('--receipt', required=True)
    review.add_argument('--annotations', type=Path, required=True)
    args = parser.parse_args()
    try:
        path = fixed_path()
        if args.command == 'report':
            print(json.dumps(report(path), ensure_ascii=False, indent=2))
            return 0
        if args.command == 'review':
            data = json.loads(args.annotations.read_text(encoding='utf-8'))
            print(json.dumps(save_review(path, args.receipt, data['observations'], data.get('unsupported', [])),
                             ensure_ascii=False))
            return 0
        if not args.verified_free_unlinked:
            raise ValueError('Confirm the approved Free project, billing and current quota first')
        limits = Limits(*args.limits)
        if args.stored_key and args.prompt_key:
            raise ValueError('Choose one key source')
        key = load_key() if args.stored_key else os.environ.get(KEY_ENV, '').strip()
        if not key and args.prompt_key:
            if not sys.stdin.isatty():
                raise ValueError('The hidden trial key prompt requires an interactive Windows terminal')
            with warnings.catch_warnings():
                warnings.simplefilter('error', getpass.GetPassWarning)
                os.environ[KEY_ENV] = getpass.getpass('pi5dart Gemini test API key (hidden): ')
            key = os.environ[KEY_ENV].strip()
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', key):
            raise ValueError('Trial key missing or invalid')
        if args.resume_known_stop:
            approve_known_stop(path, time.time())
        status = run(path, limits, lambda url, body: _post(url, body, key),
                     redact=lambda text: text.replace(key, '[REDACTED]'))
        rows = report(path)
        print(json.dumps({'status': status, 'project': PROJECT, 'reservations': len(rows),
                          'rows': [{key: val for key, val in row.items() if key not in ('output', 'review')}
                                   for row in rows]}, indent=2))
        return 0 if status == 'all_attempted' else 2
    except (ValueError, OSError, KeyError, sqlite3.Error, getpass.GetPassWarning) as exc:
        parser.exit(2, f'error: {type(exc).__name__}\n')
    finally:
        if args.command == 'run':
            os.environ.pop(KEY_ENV, None)


if __name__ == '__main__':
    raise SystemExit(main())
