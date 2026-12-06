"""DART-010B: comprehensive trial on the 58 DART-010-0 cases.

Stages (each checks its preconditions and stops on a mismatch):
  1  Flash-Lite summaries (prompt dart005-summary-v1), one 2,048-token main call per case; a main call cut by
     MAX_TOKENS may get one 4,096-token supplement (as in DART-007B1). Attempt cap 70. A case whose estimated
     input is above the TPM limit is not sent (state 'skipped', reason input_over_tpm; it counts as no call).
  2  Python number trace of every summary (no calls).
  3  Decision (gemini-decision-1, dart007-decision-v3, frozen criteria and type rules), one call for every
     summarized case. Attempt cap 62, no retries.
  4  Grade engine dart008-engine-v1 with the provisional policy v2 and a recomputed 5x5x2 grid (no calls).
  5  Measurement against the confirmed expected grades (never part of a request) and the 4.1 selection rule,
     which is fixed here before any result exists.
Ledger rules follow DART-007B1 / DART-007C: one reservation per attempt, stop on authentication, permission,
quota, 5xx or network errors, no automatic retry, earlier trial databases are refused.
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
from types import SimpleNamespace
from urllib.error import URLError

from . import grade_engine as ge
from . import grade_replay as gr
from .candidate_summary import ACCEPTED_TIERS, OPERATORS, fixed_path, kst
from .candidate_summary import MIN_INTERVAL as FLASH_INTERVAL
from .decision_trial import MIN_INTERVAL as DECISION_INTERVAL, tier_fields
from .disclosure_type import RULES, classify, split_title
from .gemini_budget import Ledger, Limits, minute_wait, pacific_day
from .gemini_contract import DECISION, FLASH, InvalidAnswer, Response, flash_call, parse_decision, usage
from .gemini_trial import ENDPOINTS, KEY_ENV, _classify, _post
from .importance_eval import (CRITERIA_SHA256, PROMPT_VERSION_V3, candidate_flags, candidate_numbers,
                              decision_input, decision_request_v3, load_criteria)
from .new_sample_summary import RULES_SHA256, recorded_key_path
from .number_trace import trace
from .summary_eval import PROMPT_VERSION, digest, format_ok, prompt_for
from .summary_trial import PROJECT, STOP_REASONS, answer_text, response_service_tier
from .trial_key import load_key


FIXTURES = Path(__file__).with_name('fixtures')
INPUTS = FIXTURES / 'dart010_inputs.json'
SELECTION = FIXTURES / 'dart010_sample_selection.json'
EXPECTED = FIXTURES / 'dart010_expected.json'
SUMMARIES = FIXTURES / 'dart010_summaries.json'
INPUTS_SHA256 = '2b5742aecc2c4357e139e6582c52de8252f44bbf46851717a52ac15ef644a437'
SELECTION_SHA256 = '2f6944cc556937eeccf67fdf63bd03d9fc63a0541087a362c9bbd2db538165f9'
EXPECTED_SHA256 = 'bcc7e78b004fa1848b42490125321238d77e5591307eae7cc1bed944303c7031'
SUMMARIES_SHA256 = '5b86704279b545a66ed30b2a67af2019bf095ddf424bdc9d2c876650305d7ddb'
SUMMARY_REQUESTS_HASH = '571535acbba2d291f6b6be9c06fd13d788b71d6abdaa1eb0199fccc1efcc6b80'
CASES = 58
GRADES = ('exclude', 'normal', 'critical')
GRADE_WORDS = {'중요': 'critical', '일반': 'normal', '제외': 'exclude'}
FLASH_DB = 'dart010-flash.sqlite3'
DECISION_DB = 'dart010-decision.sqlite3'
EARLIER_DBS = {'dart-005-quality.sqlite3', 'dart-005a-live.sqlite3', 'dart-006b1-flash.sqlite3',
               'dart-006b1s-flash.sqlite3', 'dart-006b2-decision.sqlite3', 'dart-007b1-flash.sqlite3',
               'dart-007c-decision.sqlite3'}
FLASH_CAP = 70
DECISION_CAP = 62
MAIN_TOKENS = 2048
SUPPLEMENT_TOKENS = 4096
TRACE_STATES = ('supported', 'supported_converted', 'unit_unconfirmed', 'unsupported_number', 'unknown_as_zero')
# Grid and selection rule (DART-010B-TASK 4 / 4.1), fixed before any result.
R3_VALUES = (0.20, 0.25, 0.30, 0.35, 0.40)
R4_VALUES = (0.50, 0.55, 0.60, 0.65, 0.70)
CORRECTION_VALUES = ('pass_through', 'review')
CURRENT = (0.30, 0.60, 'pass_through')
MAX_REVIEW_RATE = 0.25
KEEP_MARGIN = 1
NOT_INDEPENDENT = (35, 37, 38)       # same events as DART-007B (DART-010-0-REVIEW 2.2)
HELD_CORRECTIONS = (19, 21)
RECOMMEND_009C_AT = 3                # correction wrong answers (final) that recommend DART-009C
# What changed in each correction, from DART-010-FACTS (written before any model result).
CHANGE_KIND = {5: 'text', 8: 'text', 10: 'number', 12: 'number', 19: 'text_date', 21: 'attachment',
               22: 'date', 23: 'number', 24: 'number', 25: 'number', 27: 'number', 29: 'text', 30: 'number',
               38: 'text', 40: 'text', 44: 'number', 47: 'number', 52: 'date', 53: 'date', 54: 'date'}


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json(path, data):
    Path(path).write_bytes((json.dumps(data, ensure_ascii=False, indent=1) + '\n').encode('utf-8'))


# --- inputs and expected grades ---

def load_cases():
    """The 58 frozen inputs in selection order; file and per-case hashes are re-checked."""
    if file_hash(INPUTS) != INPUTS_SHA256 or file_hash(SELECTION) != SELECTION_SHA256:
        raise ValueError('DART-010 inputs or selection differ from the frozen files')
    cases = json.loads(INPUTS.read_text(encoding='utf-8'))['cases']
    picks = json.loads(SELECTION.read_text(encoding='utf-8'))['picks']
    if len(cases) != CASES or [c['receipt'] for c in cases] != [p['receipt'] for p in picks]:
        raise ValueError('DART-010 inputs do not follow the selection order')
    for case in cases:
        if (not re.fullmatch(r'[0-9]{14}', case['receipt']) or not case['input'].strip() or
                digest(case['input']) != case['input_sha256']):
            raise ValueError(f"DART-010 input mismatch: {case['receipt']}")
    return {c['receipt']: c for c in cases}


def parse_grading(text):
    """Rows of the DART-010-GRADING table: seq -> (grade, borderline). The confirmed column must be filled."""
    rows = {}
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if not cells or not cells[0].isdigit() or len(cells) != 7:
            continue
        seq, word, mark = int(cells[0]), cells[6], cells[5]
        if word not in GRADE_WORDS or cells[3] not in GRADE_WORDS:
            raise ValueError(f'confirmed grade missing or unknown: #{seq}')
        rows[seq] = {'company_title': cells[1], 'grade': GRADE_WORDS[word], 'reference': GRADE_WORDS[cells[3]],
                     'borderline': mark == '경계'}
    if sorted(rows) != list(range(1, CASES + 1)):
        raise ValueError('grading table does not cover #1-#58')
    return rows


def write_expected(grading, target=EXPECTED):
    """dart010_expected.json from the confirmed column of DART-010-GRADING.md (never part of a request)."""
    raw = Path(grading).read_bytes()
    rows = parse_grading(raw.decode('utf-8'))
    cases = load_cases()
    expected = {}
    for seq, (receipt, case) in enumerate(cases.items(), 1):
        row = rows[seq]
        expected[receipt] = {'seq': seq, 'company': case['company'], 'grade': row['grade'],
                             'borderline': row['borderline'], 'is_correction': case['correction'],
                             'change_kind': CHANGE_KIND.get(seq)}
    write_json(target, {'note': 'DART-010 새 표본 58건 기대 등급. DART-010-GRADING.md 확정 열(사용자 "참고안 그대로", '
                                '2026-12-06 12:34 KST). Decision 요청에 넣지 않는다. 이후 바꾸지 않는다. '
                                'change_kind는 DART-010-FACTS의 정정 변경 내용(모델 결과 전 기록).',
                        'labels': {'exclude': '제외', 'normal': '일반', 'critical': '중요(매우 중요)'},
                        'grading_sha256': hashlib.sha256(raw).hexdigest(), 'inputs_sha256': INPUTS_SHA256,
                        'expected': expected})
    return expected


def load_expected(path=EXPECTED, pinned=None):
    pinned = EXPECTED_SHA256 if pinned is None else pinned
    if pinned is None or file_hash(path) != pinned:
        raise ValueError('DART-010 expected grades are not pinned or differ from the pinned file')
    data = json.loads(Path(path).read_text(encoding='utf-8'))['expected']
    if list(data) != list(load_cases()) or any(i['grade'] not in GRADES for i in data.values()):
        raise ValueError('DART-010 expected grades do not cover the 58 cases in order')
    return data


# --- stage 1: summaries ---

SUMMARY_TABLE = 'dart010_summary'
SUMMARY_SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart010_summary (
    attempt INTEGER PRIMARY KEY, seq INTEGER NOT NULL, receipt TEXT NOT NULL, kind TEXT NOT NULL,
    max_output_tokens INTEGER NOT NULL, model TEXT NOT NULL, input_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL, request_hash TEXT NOT NULL, run_id INTEGER NOT NULL,
    started REAL NOT NULL, pacific_day TEXT NOT NULL, estimated_input INTEGER NOT NULL,
    state TEXT NOT NULL, reason TEXT, http_status INTEGER, finish_reason TEXT, service_tier TEXT,
    elapsed_ms INTEGER, actual_input INTEGER, usage TEXT, output TEXT,
    UNIQUE (receipt, kind)
)
'''
SUMMARY_RUN_SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart010_summary_run (
    id INTEGER PRIMARY KEY, started REAL NOT NULL, operator TEXT NOT NULL, key_source TEXT NOT NULL,
    project TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL, attempt_cap INTEGER NOT NULL,
    min_interval REAL NOT NULL, limits TEXT NOT NULL, inputs_sha256 TEXT NOT NULL, requests_sha256 TEXT NOT NULL,
    max_output_tokens INTEGER NOT NULL, supplement_tokens INTEGER NOT NULL, key_path TEXT NOT NULL
)
'''


def summary_request(case, tokens=MAIN_TOKENS):
    return flash_call(prompt_for(case), max_output_tokens=tokens)


def summary_requests_digest(cases):
    return digest('|'.join(hashlib.sha256(summary_request(c).body).hexdigest() for c in cases.values()))


def frozen_summary_cases(pinned=None):
    cases = load_cases()
    pinned = SUMMARY_REQUESTS_HASH if pinned is None else pinned
    if PROMPT_VERSION != 'dart005-summary-v1' or pinned is None or summary_requests_digest(cases) != pinned:
        raise ValueError('DART-010B summary requests are not pinned or differ from the pinned requests')
    return cases


def checked(path, name):
    from .replay import checked_db
    path, exists = checked_db(path)
    if path.name in EARLIER_DBS or path.name != name:
        raise ValueError('Earlier or foreign trial databases must not be used')
    return path, exists


def summary_tables(db):
    db.execute(SUMMARY_SCHEMA)
    db.execute(SUMMARY_RUN_SCHEMA)


def start_summary_run(path, operator, key_source, limits, now, key_path='-', pinned=None):
    if operator not in OPERATORS or key_source not in ('stored-key', 'mock'):
        raise ValueError('Record who runs the trial and where the key comes from')
    checked(path, FLASH_DB)
    cases = frozen_summary_cases(pinned)
    with Ledger(path).write() as db:
        summary_tables(db)
        return db.execute('''INSERT INTO dart010_summary_run (started, operator, key_source, project, model,
            prompt_version, attempt_cap, min_interval, limits, inputs_sha256, requests_sha256, max_output_tokens,
            supplement_tokens, key_path) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                          (now, operator, key_source, PROJECT, FLASH, PROMPT_VERSION, FLASH_CAP, FLASH_INTERVAL,
                           json.dumps([limits.rpm, limits.tpm, limits.rpd]), file_hash(INPUTS),
                           summary_requests_digest(cases), MAIN_TOKENS, SUPPLEMENT_TOKENS, str(key_path))).lastrowid


def report(path, name, table):
    path, exists = checked(path, name)
    if not exists:
        return {'runs': [], 'rows': []}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute('SELECT 1 FROM sqlite_master WHERE name=? AND type=?', (table, 'table')).fetchone():
            raise ValueError(f'This is not a {table} database')
        return {'runs': [dict(r) for r in db.execute(f'SELECT * FROM {table}_run ORDER BY id')],
                'rows': [dict(r) for r in db.execute(f'SELECT * FROM {table} ORDER BY rowid')]}


def summary_report(path):
    return report(path, FLASH_DB, SUMMARY_TABLE)


def _reserve_summary(db, run_id, seq, kind, case, call, limits, now):
    table = SUMMARY_TABLE
    if db.execute(f"SELECT 1 FROM {table} WHERE state IN ('reserved','stopped')").fetchone():
        return 'previous_stop_or_uncertain'
    last_two = db.execute(f"""SELECT state, finish_reason FROM {table} WHERE state != 'skipped'
                              ORDER BY attempt DESC LIMIT 2""").fetchall()
    if len(last_two) == 2 and all(s == 'held' and f != 'MAX_TOKENS' for s, f in last_two):
        return 'consecutive_held'
    if db.execute(f'SELECT 1 FROM {table} WHERE receipt=? AND kind=?', (case['receipt'], kind)).fetchone():
        return 'already_reserved'
    if kind == 'supplement' and not db.execute(
            f"""SELECT 1 FROM {table} WHERE receipt=? AND kind='main' AND state='held'
                AND finish_reason='MAX_TOKENS'""", (case['receipt'],)).fetchone():
        return 'not_truncated'
    attempts = db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    calls = db.execute(f"SELECT COUNT(*) FROM {table} WHERE state != 'skipped'").fetchone()[0]
    if call.estimated_input > limits.tpm:
        db.execute(f'''INSERT INTO {table} (attempt,seq,receipt,kind,max_output_tokens,model,input_hash,
            prompt_version,request_hash,run_id,started,pacific_day,estimated_input,state,reason)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'skipped','input_over_tpm')''',
                   (attempts + 1, seq, case['receipt'], kind, MAIN_TOKENS if kind == 'main' else SUPPLEMENT_TOKENS,
                    call.model, case['input_sha256'], PROMPT_VERSION, hashlib.sha256(call.body).hexdigest(),
                    run_id, now, pacific_day(now)[0], call.estimated_input))
        return 'skipped'
    if calls >= FLASH_CAP:
        return 'trial_cap'
    last = db.execute(f"SELECT MAX(started) FROM {table} WHERE state != 'skipped'").fetchone()[0]
    if last is not None and now - last < FLASH_INTERVAL:
        return 'interval'
    day, _ = pacific_day(now)
    if db.execute(f"SELECT COUNT(*) FROM {table} WHERE pacific_day=? AND state != 'skipped'",
                  (day,)).fetchone()[0] >= limits.rpd:
        return 'local_rpd'
    window = db.execute(f'''SELECT started, MAX(estimated_input, COALESCE(actual_input,0)) FROM {table}
        WHERE started>? AND state != 'skipped' ORDER BY started''', (now - 60,)).fetchall()
    if minute_wait(window, call.estimated_input, limits, now) > now:
        return 'local_rpm_or_tpm'
    db.execute(f'''INSERT INTO {table} (attempt,seq,receipt,kind,max_output_tokens,model,input_hash,
        prompt_version,request_hash,run_id,started,pacific_day,estimated_input,state)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'reserved')''',
               (attempts + 1, seq, case['receipt'], kind, MAIN_TOKENS if kind == 'main' else SUPPLEMENT_TOKENS,
                call.model, case['input_sha256'], PROMPT_VERSION, hashlib.sha256(call.body).hexdigest(),
                run_id, now, day, call.estimated_input))
    return None


def summary_attempt(path, run_id, receipt, kind, limits, transport, cases, *, clock=time.time,
                    redact=lambda t: t):
    checked(path, FLASH_DB)
    case = cases.get(receipt)
    tokens = {'main': MAIN_TOKENS, 'supplement': SUPPLEMENT_TOKENS}.get(kind)
    if case is None or tokens is None:
        raise ValueError('Only the fixed cases and their frozen Flash-Lite requests are allowed')
    call = summary_request(case, tokens)
    seq = list(cases).index(receipt) + 1
    with Ledger(path).write() as db:
        summary_tables(db)
        if stop := _reserve_summary(db, run_id, seq, kind, case, call, limits, clock()):
            return stop
    start = time.monotonic()
    http_status = finish = output = tier = None
    use = {}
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
        finish, use = result.finish_reason, result.usage or {}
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
        db.execute(f'''UPDATE {SUMMARY_TABLE} SET state=?,reason=?,http_status=?,finish_reason=?,service_tier=?,
            elapsed_ms=?,actual_input=?,usage=?,output=? WHERE receipt=? AND kind=? AND state='reserved' ''',
                   (state, reason, http_status, finish, tier, elapsed, use.get('input'), json.dumps(use), output,
                    receipt, kind))
    return state


def summary_run(path, run_id, limits, transport, *, clock=time.time, sleep=time.sleep, redact=lambda t: t,
                pinned=None):
    """Main calls in table order, then one supplement for each main call cut by MAX_TOKENS."""
    cases = frozen_summary_cases(pinned)
    called = False

    def one(receipt, kind):
        nonlocal called
        if called:
            sleep(FLASH_INTERVAL + 0.5)
        status = summary_attempt(path, run_id, receipt, kind, limits, transport, cases, clock=clock, redact=redact)
        if status not in ('already_reserved', 'not_truncated', 'skipped'):
            called = True
        return status

    for receipt in cases:
        status = one(receipt, 'main')
        if status not in ('summarized', 'held', 'already_reserved', 'skipped'):
            return status
    for row in summary_report(path)['rows']:
        if row['kind'] == 'main' and row['state'] == 'held' and row['finish_reason'] == 'MAX_TOKENS':
            status = one(row['receipt'], 'supplement')
            if status not in ('summarized', 'held', 'already_reserved'):
                return status
    if len([r for r in summary_report(path)['rows'] if r['kind'] == 'main']) < CASES:
        return 'incomplete'
    return 'all_attempted'


def final_summary_rows(path):
    best = {}
    for row in summary_report(path)['rows']:
        if row['receipt'] not in best or row['kind'] == 'supplement':
            best[row['receipt']] = row
    return best


def build_summaries(path, target=SUMMARIES):
    """dart010_summaries.json from the trial DB (summaries are never edited)."""
    cases = load_cases()
    best = final_summary_rows(path)
    rows = []
    for seq, (receipt, case) in enumerate(cases.items(), 1):
        row = best.get(receipt)
        state = row['state'] if row else 'missing'
        rows.append({'seq': seq, 'receipt': receipt, 'company': case['company'], 'title': case['title'],
                     'state': state, 'reason': row and row['reason'], 'kind': row and row['kind'],
                     'finish_reason': row and row['finish_reason'],
                     'max_output_tokens': row and row['max_output_tokens'], 'input_sha256': case['input_sha256'],
                     'request_sha256': row and row['request_hash'], 'output': row and row['output'],
                     'output_sha256': digest(row['output']) if row and row['output'] else None})
    write_json(target, {'note': 'DART-010B Flash-Lite 요약(고치지 않음). summarized만 Decision 입력에 쓴다. '
                                'kind supplement는 MAX_TOKENS 보충 호출(출력 상한 4,096) 결과다.',
                        'prompt_version': PROMPT_VERSION, 'source': FLASH_DB, 'summaries': rows})
    return rows


def load_summaries(path=SUMMARIES, pinned=None):
    pinned = SUMMARIES_SHA256 if pinned is None else pinned
    if pinned is None or file_hash(path) != pinned:
        raise ValueError('DART-010 summaries are not pinned or differ from the pinned file')
    cases = load_cases()
    rows = json.loads(Path(path).read_text(encoding='utf-8'))['summaries']
    if [r['receipt'] for r in rows] != list(cases):
        raise ValueError('DART-010 summaries do not follow the case order')
    for row in rows:
        if row['input_sha256'] != cases[row['receipt']]['input_sha256'] or (
                row['output'] is not None and digest(row['output']) != row['output_sha256']):
            raise ValueError(f"summary mismatch: {row['receipt']}")
    return {r['receipt']: r for r in rows}


# --- stage 2: number trace ---

def traces(summaries=None):
    cases = load_cases()
    summaries = load_summaries() if summaries is None else summaries
    out = {}
    for receipt, row in summaries.items():
        if row['state'] == 'summarized':
            out[receipt] = trace(row['output'], cases[receipt]['input'])
    return out


# --- stage 3: Decision ---

DECISION_TABLE = 'dart010_decision'
DECISION_SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart010_decision (
    id INTEGER PRIMARY KEY, seq INTEGER NOT NULL, receipt TEXT NOT NULL UNIQUE,
    model TEXT NOT NULL, prompt_version TEXT NOT NULL, request_hash TEXT NOT NULL, run_id INTEGER NOT NULL,
    started REAL NOT NULL, pacific_day TEXT NOT NULL, estimated_input INTEGER NOT NULL,
    state TEXT NOT NULL, reason TEXT, http_status INTEGER, elapsed_ms INTEGER, usage TEXT,
    choice TEXT, confidence REAL, probabilities TEXT, tier_fields TEXT, response TEXT
)
'''
DECISION_RUN_SCHEMA = '''
CREATE TABLE IF NOT EXISTS dart010_decision_run (
    id INTEGER PRIMARY KEY, started REAL NOT NULL, operator TEXT NOT NULL, key_source TEXT NOT NULL,
    project TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL, attempt_cap INTEGER NOT NULL,
    calls INTEGER NOT NULL, min_interval REAL NOT NULL, limits TEXT NOT NULL, criteria_sha256 TEXT NOT NULL,
    rules_sha256 TEXT NOT NULL, summaries_sha256 TEXT NOT NULL, requests_sha256 TEXT NOT NULL,
    key_path TEXT NOT NULL
)
'''


def decision_items(summaries=None):
    """Summarized cases in table order with verified numbers, flags and classifier types."""
    if file_hash(RULES) != RULES_SHA256:
        raise ValueError('DART-007 type rules differ from the F2 rules file')
    cases = load_cases()
    summaries = load_summaries() if summaries is None else summaries
    items = {}
    for seq, (receipt, case) in enumerate(cases.items(), 1):
        row = summaries[receipt]
        if row['state'] != 'summarized':
            continue
        summary = row['output']
        items[receipt] = {'seq': seq, 'case': case, 'summary': summary,
                          'numbers': candidate_numbers(case, summary), 'flags': candidate_flags(case, summary),
                          'types': classify(case['title'])}
    return items


def decision_requests(summaries=None, criteria=None):
    criteria = load_criteria() if criteria is None else criteria
    return {r: dict(i, call=decision_request_v3(i['case'], i['summary'], i['numbers'], i['types'], criteria))
            for r, i in decision_items(summaries).items()}


def decision_requests_digest(requests):
    return digest('|'.join(f'{r}:{hashlib.sha256(v["call"].body).hexdigest()}' for r, v in requests.items()))


def decision_tables(db):
    db.execute(DECISION_SCHEMA)
    db.execute(DECISION_RUN_SCHEMA)


def decision_report(path):
    return report(path, DECISION_DB, DECISION_TABLE)


def start_decision_run(path, operator, key_source, limits, now, requests, key_path='-', summaries_sha256=None):
    if operator not in OPERATORS or key_source not in ('stored-key', 'mock'):
        raise ValueError('Record who runs the trial and where the key comes from')
    if len(requests) > DECISION_CAP or any(v['call'].model != DECISION for v in requests.values()):
        raise ValueError('Decision requests exceed the cap or use another model')
    checked(path, DECISION_DB)
    with Ledger(path).write() as db:
        decision_tables(db)
        return db.execute('''INSERT INTO dart010_decision_run (started, operator, key_source, project, model,
            prompt_version, attempt_cap, calls, min_interval, limits, criteria_sha256, rules_sha256,
            summaries_sha256, requests_sha256, key_path) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                          (now, operator, key_source, PROJECT, DECISION, PROMPT_VERSION_V3, DECISION_CAP,
                           len(requests), DECISION_INTERVAL, json.dumps([limits.rpm, limits.tpm, limits.rpd]),
                           CRITERIA_SHA256, file_hash(RULES), summaries_sha256 or file_hash(SUMMARIES),
                           decision_requests_digest(requests), str(key_path))).lastrowid


def _reserve_decision(db, run_id, receipt, item, limits, now):
    call, table = item['call'], DECISION_TABLE
    if db.execute(f"SELECT 1 FROM {table} WHERE state IN ('reserved','stopped')").fetchone():
        return 'previous_stop_or_uncertain'
    if [r[0] for r in db.execute(f'SELECT state FROM {table} ORDER BY id DESC LIMIT 2')] == ['invalid', 'invalid']:
        return 'consecutive_invalid'
    if db.execute(f'SELECT 1 FROM {table} WHERE receipt=?', (receipt,)).fetchone():
        return 'already_reserved'
    if db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] >= DECISION_CAP:
        return 'trial_cap'
    last = db.execute(f'SELECT MAX(started) FROM {table}').fetchone()[0]
    if last is not None and now - last < DECISION_INTERVAL:
        return 'interval'
    day, _ = pacific_day(now)
    if db.execute(f'SELECT COUNT(*) FROM {table} WHERE pacific_day=?', (day,)).fetchone()[0] >= limits.rpd:
        return 'local_rpd'
    window = db.execute(f'SELECT started, estimated_input FROM {table} WHERE started>? ORDER BY started',
                        (now - 60,)).fetchall()
    if call.estimated_input > limits.tpm or minute_wait(window, call.estimated_input, limits, now) > now:
        return 'local_rpm_or_tpm'
    db.execute(f'''INSERT INTO {table} (seq,receipt,model,prompt_version,request_hash,run_id,started,pacific_day,
        estimated_input,state) VALUES(?,?,?,?,?,?,?,?,?,'reserved')''',
               (item['seq'], receipt, call.model, PROMPT_VERSION_V3, hashlib.sha256(call.body).hexdigest(), run_id,
                now, day, call.estimated_input))
    return None


def decision_attempt(path, run_id, receipt, limits, transport, requests, *, clock=time.time):
    checked(path, DECISION_DB)
    item = requests.get(receipt)
    if item is None or item['call'].model != DECISION:
        raise ValueError('Only the Decision requests of the summarized cases are allowed')
    with Ledger(path).write() as db:
        decision_tables(db)
        if stop := _reserve_decision(db, run_id, receipt, item, limits, clock()):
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
        db.execute(f'''UPDATE {DECISION_TABLE} SET state=?,reason=?,http_status=?,elapsed_ms=?,usage=?,choice=?,
            confidence=?,probabilities=?,tier_fields=?,response=? WHERE receipt=? AND state='reserved' ''',
                   (state, reason, http_status, elapsed, json.dumps(tokens), answer and answer['choice'],
                    answer and answer['confidence'], answer and json.dumps(answer['probabilities']),
                    json.dumps(tiers), None if data is None else json.dumps(data, ensure_ascii=False), receipt))
    return state


def decision_run(path, run_id, limits, transport, requests, *, clock=time.time, sleep=time.sleep):
    first = True
    for receipt in requests:
        if not first:
            sleep(DECISION_INTERVAL + 0.5)
        status = decision_attempt(path, run_id, receipt, limits, transport, requests, clock=clock)
        if status == 'already_reserved':
            continue
        first = False
        if status not in ('answered', 'invalid'):
            return status
    return 'all_attempted'


# --- stages 4 and 5: engine and measurement (no calls) ---

def decisions_of(rows, requests):
    """receipt -> engine decision dict from stored rows (answers re-parsed against the request)."""
    out = {}
    for row in rows:
        if row['state'] != 'answered' or row['receipt'] not in requests:
            out[row['receipt']] = {'state': 'invalid' if row['state'] == 'invalid' else 'error'}
            continue
        data = json.loads(row['response']) if isinstance(row['response'], str) else row['response']
        try:
            parsed = parse_decision(data, requests[row['receipt']]['call'])
        except (InvalidAnswer, AttributeError, TypeError, ValueError, KeyError):
            out[row['receipt']] = {'state': 'invalid'}
        else:
            out[row['receipt']] = {'state': 'answered', **parsed}
    return out


def engine_items(summaries, decisions, expected, requests):
    cases = load_cases()
    items = {}
    for seq, (receipt, case) in enumerate(cases.items(), 1):
        row = summaries[receipt]
        state = row['state'] if row['state'] in ge.SUMMARY_STATES else 'missing'
        flags = requests[receipt]['flags'] if receipt in requests else {}
        decision = decisions.get(receipt, {'state': 'missing'})
        items[receipt] = (ge.EngineInput(
            receipt_no=receipt, company=case['company'], title=case['title'], types=tuple(classify(case['title'])),
            is_correction=split_title(case['title'])[2], summary_state=state, number_flags=dict(flags),
            decision=decision, meta={'prompt_version': PROMPT_VERSION_V3, 'criteria_sha256': CRITERIA_SHA256,
                                     'rules_sha256': RULES_SHA256, 'summary_sha256': row['output_sha256']}),
            expected[receipt]['grade'], seq)
    return items


def tally(pairs):
    """[(EngineResult, expected)] -> counts; wrong = final differs from expected and is not review."""
    out = {'cases': len(pairs), 'model_answered': 0, 'model_correct': 0, 'final_correct': 0, 'review': 0,
           'wrong': 0, 'critical_missed': 0, 'false_critical': 0}
    for result, expected in pairs:
        out['model_answered'] += result.model_grade is not None
        out['model_correct'] += result.model_grade == expected
        if result.final_grade == 'review':
            out['review'] += 1
        else:
            out['final_correct'] += result.final_grade == expected
            out['wrong'] += result.final_grade != expected
            out['critical_missed'] += expected == 'critical' and result.final_grade in ('exclude', 'normal')
            out['false_critical'] += expected == 'exclude' and result.final_grade == 'critical'
    return out


def grid(new_items, old_items):
    """Every (R3, R4, correction) cell on the new 58, the old 54 (DART-008 replay inputs) and both together."""
    cells = {}
    for a in R3_VALUES:
        for b in R4_VALUES:
            for mode in CORRECTION_VALUES:
                policy = ge.candidate_policy(a, b, mode)
                new = [(ge.evaluate(i, policy), e) for i, e, _ in new_items.values()]
                old = [(ge.evaluate(i, policy), e) for i, e, _ in old_items.values()]
                cells[(a, b, mode)] = {'new': tally(new), 'old': tally(old), 'combined': tally(new + old)}
    return cells


def choose(cells):
    """Rule 4.1: drop cells whose combined review rate is above 25%; fewest combined wrong, then fewer
    reviews, then closest to the current values; keep the current values when the best differs by <=1 wrong."""
    def distance(key):
        return abs(key[0] - CURRENT[0]) + abs(key[1] - CURRENT[1]) + (key[2] != CURRENT[2])

    allowed = {k: v for k, v in cells.items()
               if v['combined']['review'] / v['combined']['cases'] <= MAX_REVIEW_RATE}
    if not allowed:
        return {'choice': None, 'reason': 'no_cell_within_review_limit', 'best': None}
    best = min(allowed, key=lambda k: (allowed[k]['combined']['wrong'], allowed[k]['combined']['review'],
                                       distance(k)))
    current = cells[CURRENT]['combined']
    if CURRENT in allowed and current['wrong'] - allowed[best]['combined']['wrong'] <= KEEP_MARGIN:
        return {'choice': CURRENT, 'reason': 'keep_current', 'best': best}
    return {'choice': best, 'reason': 'grid_best', 'best': best}


def confusion(rows, key):
    table = {e: Counter() for e in GRADES}
    for row in rows:
        table[row['expected']][row[key] or 'none'] += 1
    return {e: dict(c) for e, c in table.items()}


def measure(summaries, decisions, expected, requests, policy, old_items, summary_rows=(), decision_rows=()):
    items = engine_items(summaries, decisions, expected, requests)
    cases = load_cases()
    selection = {p['receipt']: p for p in json.loads(SELECTION.read_text(encoding='utf-8'))['picks']}
    trace_by = traces(summaries)
    rows = []
    for receipt, (item, grade, seq) in items.items():
        result = ge.evaluate(item, policy)
        counts = trace_by[receipt]['counts'] if receipt in trace_by else None
        rows.append({'seq': seq, 'receipt': receipt, 'company': item.company, 'title': item.title,
                     'quota_type': selection[receipt]['quota_type'], 'types': list(item.types),
                     'is_correction': item.is_correction, 'change_kind': expected[receipt]['change_kind'],
                     'borderline': expected[receipt]['borderline'], 'expected': grade,
                     'summary_state': summaries[receipt]['state'], 'summary_reason': summaries[receipt]['reason'],
                     'trace_counts': counts and {s: counts.get(s, 0) for s in TRACE_STATES},
                     'decision_state': item.decision.get('state'), 'model_grade': result.model_grade,
                     'confidence': result.confidence, 'probabilities': result.probabilities,
                     'final_grade': result.final_grade, 'reasons': list(result.reasons),
                     'annotations': result.annotations})
    pairs = {r['receipt']: (ge.evaluate(items[r['receipt']][0], policy), r['expected']) for r in rows}

    def subset(pick):
        return tally([pairs[r['receipt']] for r in rows if pick(r)])

    by_type = {}
    for r in rows:
        by_type.setdefault(r['quota_type'], []).append(r['receipt'])
    corrections = [r for r in rows if r['is_correction']]
    correction_wrong = sum(r['final_grade'] not in ('review', r['expected']) for r in corrections)
    kinds = sorted({r['change_kind'] for r in corrections})
    cells = grid(items, old_items)
    chosen = choose(cells)
    summary_calls = [r for r in summary_rows if r['state'] != 'skipped']
    trace_total = Counter()
    for t in trace_by.values():
        trace_total.update({s: t['counts'].get(s, 0) for s in TRACE_STATES})
    return {
        'policy_sha256': ge.policy_sha256(policy),
        'cases': rows,
        'overall': tally(list(pairs.values())),
        'corrections': subset(lambda r: r['is_correction']),
        'non_corrections': subset(lambda r: not r['is_correction']),
        'independent_55': subset(lambda r: r['seq'] not in NOT_INDEPENDENT),
        'by_type': {t: tally([pairs[x] for x in rs]) for t, rs in sorted(by_type.items())},
        'by_change_kind': {k: subset(lambda r, k=k: r['change_kind'] == k) for k in kinds},
        'confusion_model': confusion(rows, 'model_grade'),
        'confusion_final': confusion(rows, 'final_grade'),
        'wrong_model': [{k: r[k] for k in ('seq', 'receipt', 'company', 'expected', 'model_grade', 'confidence',
                                           'probabilities', 'final_grade', 'reasons', 'is_correction')}
                        for r in rows if r['model_grade'] not in (None, r['expected'])],
        'wrong_final': [r['seq'] for r in rows if r['final_grade'] not in ('review', r['expected'])],
        'risk_final': {'critical_as_exclude_or_normal': [r['seq'] for r in rows if r['expected'] == 'critical'
                                                         and r['final_grade'] in ('exclude', 'normal')],
                       'exclude_as_critical': [r['seq'] for r in rows if r['expected'] == 'exclude'
                                               and r['final_grade'] == 'critical']},
        'correction_exclude_model': dict(Counter(r['model_grade'] or 'none' for r in corrections
                                                 if r['expected'] == 'exclude')),
        'correction_wrong_final': correction_wrong,
        'recommend_009c': correction_wrong >= RECOMMEND_009C_AT,
        'held_corrections': [r for r in rows if r['seq'] in HELD_CORRECTIONS],
        'summary_quality': {
            'states': dict(Counter(r['summary_state'] for r in rows)),
            'truncated_main': sum(r['kind'] == 'main' and r['finish_reason'] == 'MAX_TOKENS' for r in summary_rows),
            'supplements': sum(r['kind'] == 'supplement' for r in summary_rows),
            'skipped': [r['seq'] for r in summary_rows if r['state'] == 'skipped'],
            'trace_status_totals': dict(trace_total),
            'flash_calls': len(summary_calls),
            'flash_tokens': token_totals(summary_calls),
            'decision_calls': len(decision_rows),
            'decision_tokens': token_totals(decision_rows)},
        'grid': {f'{a:.2f}|{b:.2f}|{m}': v for (a, b, m), v in cells.items()},
        'choice': {'choice': chosen['choice'] and list(chosen['choice']), 'reason': chosen['reason'],
                   'best': chosen['best'] and list(chosen['best']),
                   'current_combined': cells[CURRENT]['combined'],
                   'best_combined': chosen['best'] and cells[chosen['best']]['combined']},
    }


def token_totals(rows):
    total = Counter()
    for row in rows:
        use = json.loads(row['usage']) if row.get('usage') else {}
        for key in ('input', 'output', 'total'):
            if isinstance(use.get(key), int):
                total[key] += use[key]
    return dict(total, per_call_input=round(total['input'] / len(rows)) if rows else None)


def evaluation(flash_path, decision_path, summaries=None):
    """Stages 4 and 5 from the stored rows (no calls)."""
    summaries = load_summaries() if summaries is None else summaries
    requests = decision_requests(summaries)
    decision_rows = decision_report(decision_path)['rows']
    return measure(summaries, decisions_of(decision_rows, requests), load_expected(), requests, gr.load_policy(),
                   gr.engine_inputs(), summary_report(flash_path)['rows'], decision_rows)


def export(flash_path, decision_path, folder):
    """Evidence without key, headers or auth data: every attempt, Decision inputs and the measurement; LF."""
    cases = load_cases()
    summaries = load_summaries()
    requests = decision_requests(summaries)
    flash = summary_report(flash_path)
    decide = decision_report(decision_path)
    attempts = []
    for row in flash['rows']:
        case = cases[row['receipt']]
        item = {k: row[k] for k in ('attempt', 'seq', 'receipt', 'kind', 'max_output_tokens', 'model',
                                    'prompt_version', 'state', 'reason', 'http_status', 'finish_reason',
                                    'service_tier', 'elapsed_ms', 'pacific_day', 'estimated_input',
                                    'request_hash', 'output')}
        item.update(company=case['company'], started_kst=kst(row['started']),
                    usage=json.loads(row['usage']) if row['usage'] else None,
                    output_sha256=digest(row['output']) if row['output'] else None,
                    trace=trace(row['output'], case['input']) if row['output'] else None)
        attempts.append(item)
    inputs = [{'seq': v['seq'], 'receipt': r, 'company': v['case']['company'], 'types': v['types'],
               'flags': v['flags'], 'request_sha256': hashlib.sha256(v['call'].body).hexdigest(),
               'estimated_input': v['call'].estimated_input,
               'input': decision_input(v['case'], v['summary'], v['numbers'])} for r, v in requests.items()]
    calls = []
    for row in decide['rows']:
        item = {k: row[k] for k in ('id', 'seq', 'receipt', 'model', 'prompt_version', 'request_hash',
                                    'pacific_day', 'estimated_input', 'state', 'reason', 'http_status',
                                    'elapsed_ms', 'choice', 'confidence')}
        item.update(started_kst=kst(row['started']), usage=json.loads(row['usage']) if row['usage'] else None,
                    probabilities=json.loads(row['probabilities']) if row['probabilities'] else None,
                    tier_fields=json.loads(row['tier_fields']) if row['tier_fields'] else [],
                    response=json.loads(row['response']) if row['response'] else None)
        calls.append(item)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    meta = {'excluded': 'API key, request headers and authentication data are not stored in the DB and are not '
                        'exported',
            'flash_runs': [dict(r, started_kst=kst(r['started'])) for r in flash['runs']],
            'decision_runs': [dict(r, started_kst=kst(r['started'])) for r in decide['runs']],
            'inputs_sha256': INPUTS_SHA256, 'expected_sha256': EXPECTED_SHA256,
            'summaries_sha256': file_hash(SUMMARIES), 'criteria_sha256': CRITERIA_SHA256,
            'rules_sha256': RULES_SHA256, 'policy_file_sha256': gr.POLICY_FILE_SHA256,
            'old_answers_sha256': gr.EVIDENCE_SHA256}
    write_json(folder / 'summaries.json', {'meta': meta, 'attempts': attempts})
    write_json(folder / 'decisions.json', {'meta': meta, 'inputs': inputs, 'calls': calls})
    write_json(folder / 'measurement.json', {'meta': meta, 'measurement': evaluation(flash_path, decision_path,
                                                                                    summaries)})
    names = ('summaries.json', 'decisions.json', 'measurement.json')
    (folder / 'SHA256SUMS.txt').write_bytes(''.join(f'{file_hash(folder / n)}  {n}\n' for n in names)
                                            .encode('ascii'))
    return names


# --- CLI ---

def main():
    parser = argparse.ArgumentParser(description='DART-010B comprehensive trial')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('summaries', 'decisions'):
        execute = commands.add_parser(name)
        execute.add_argument('--verified-free-unlinked', action='store_true')
        execute.add_argument('--limits', nargs=3, type=int, required=True, metavar=('RPM', 'TPM', 'RPD'))
        execute.add_argument('--stored-key', action='store_true')
        execute.add_argument('--operator', choices=OPERATORS, required=True)
    commands.add_parser('status')
    args = parser.parse_args()
    try:
        flash_path = fixed_path(SimpleNamespace(db_name=FLASH_DB))
        decision_path = fixed_path(SimpleNamespace(db_name=DECISION_DB))
        if args.command == 'status':
            out = {}
            for label, path, fn in (('summaries', flash_path, summary_report),
                                    ('decisions', decision_path, decision_report)):
                rows = fn(path)['rows']
                out[label] = {'rows': len(rows), 'states': dict(Counter(r['state'] for r in rows))}
            print(json.dumps(out, indent=2))
            return 0
        if not args.verified_free_unlinked or not args.stored_key:
            raise ValueError('Confirm the approved Free project and use the DPAPI store (--stored-key)')
        limits = Limits(*args.limits)
        if args.command == 'summaries':
            frozen_summary_cases()
        else:
            requests = decision_requests()
        key = load_key()
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', key):
            raise ValueError('Trial key missing or invalid')
        transport = lambda url, body: _post(url, body, key)  # noqa: E731
        if args.command == 'summaries':
            run_id = start_summary_run(flash_path, args.operator, 'stored-key', limits, time.time(),
                                       key_path=recorded_key_path())
            status = summary_run(flash_path, run_id, limits, transport,
                                 redact=lambda text: text.replace(key, '[REDACTED]'))
            rows = summary_report(flash_path)['rows']
        else:
            run_id = start_decision_run(decision_path, args.operator, 'stored-key', limits, time.time(), requests,
                                        key_path=recorded_key_path())
            status = decision_run(decision_path, run_id, limits, transport, requests)
            rows = decision_report(decision_path)['rows']
        print(json.dumps({'status': status, 'project': PROJECT, 'attempts': len(rows),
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
