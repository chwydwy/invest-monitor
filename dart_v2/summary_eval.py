"""Offline preparation and adjudication for DART-005 disclosure summaries."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .gemini_contract import InvalidAnswer, flash_call, parse_answer
from .replay import APPLICATION_ID, checked_db


CORPUS = Path(__file__).with_name('fixtures') / 'dart005_cases.json'
PROMPT_VERSION = 'dart005-summary-v1'
OUTPUT_LIMIT = 1024
PROMPT = """다음 공시 입력만을 근거로 한국어로 작성하세요.
핵심 사실을 먼저 1~3문장으로 쓰고, 주요 수치·일정·정정 전후는 필요한 만큼 '- 항목: 값'으로 적으세요.
마지막에 '투자자 유의사항:'을 쓰고 원문의 조건·변경 가능성·미확정 사항을 설명하세요. 근거가 없으면 '원문 발췌에 명시된 유의사항 없음'이라고 쓰세요.
계약·사업의 대상을 정확히 구분하고, 수치의 단위·기준·통화와 날짜의 역할을 보존하세요.
선정·검토·승인·체결·완료는 서로 다릅니다. 원문이 확정하지 않은 내용을 확정으로 쓰지 마세요.
정정인 경우 실제 바뀐 항목과 정정 전·후를 명시하세요. 계획 전체가 변경됐다고 가정하지 마세요.
원문에 없는 수치·사실·해석·전망을 추가하지 마세요. 중요도 등급·SCORE·SEND 여부는 출력하지 마세요."""

UNITS = {'KRW': ('currency_krw', 1), '원': ('currency_krw', 1),
         '만원': ('currency_krw', 10**4),
         '억원': ('currency_krw', 10**8), '조원': ('currency_krw', 10**12),
         'USD': ('currency_usd', 1), 'shares': ('shares', 1), '주': ('shares', 1),
         '만주': ('shares', 10_000), 'percent': ('ratio', 1), '%': ('ratio', 1),
         'pp': ('percentage_points', 1), '%p': ('percentage_points', 1)}
FORMAT = re.compile(r'(?m)^투자자 유의사항:\s*\S')
GRADE = re.compile(r'(?im)^\s*(?:IMPORTANCE|SCORE)\s*:.*$')


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def load_cases():
    data = json.loads(CORPUS.read_text(encoding='utf-8'))
    receipts = set()
    for case in data:
        receipt = case['receipt']
        if (not re.fullmatch(r'[0-9]{14}', receipt) or receipt in receipts or
                digest(case['input']) != case['input_sha256']):
            raise ValueError('Unverified or duplicate disclosure fixture')
        receipts.add(receipt)
    return data


def prompt_for(case):
    return f"{PROMPT}\n\n제목: {case['company']} - {case['title']}\n\n공시 입력:\n{case['input']}"


def flash_input(case):
    return flash_call(prompt_for(case), max_output_tokens=OUTPUT_LIMIT)


def format_ok(text):
    if not isinstance(text, str) or not re.search('[가-힣]', text) or GRADE.search(text):
        return False
    split = FORMAT.search(text)
    return bool(split and text[:split.start()].strip())


def number_error(fact, value, unit):
    target, multiplier = UNITS[fact['unit']]
    observed, scale = UNITS.get(unit, (None, 1)) if isinstance(unit, str) else (None, 1)
    if target != observed:
        return 'unit_error'
    try:
        amount = Decimal(str(value))
        expected = Decimal(fact['expected']) * multiplier
        if amount * scale == expected:
            return None
        if any(unit_type == target and alternative != scale and amount * alternative == expected
               for unit_type, alternative in UNITS.values()):
            return 'unit_error'
    except InvalidOperation:
        pass
    return 'number_error'


def score(case, output, observations, unsupported=(), *, source='mock'):
    """A reviewer maps output spans to facts, then this function adjudicates them.

    Text and date values use the declared normalized wording or ISO date. A
    missing observation means the reviewer verified that the fact is absent.
    """
    if source == 'historical_v1':
        output = GRADE.sub('', output).strip()
    if not format_ok(output):
        return {'status': 'held', 'issues': [{'category': 'output_format'}]}
    expected = {fact['id']: fact for fact in case['facts']}
    if set(observations) - expected.keys():
        raise ValueError('Unexpected evaluation fact ID')
    if any(not quote or quote not in output for quote in unsupported):
        raise ValueError('Unsupported-claim evidence must be an output span')
    issues = [{'category': 'unsupported_claim', 'quote': quote} for quote in unsupported]
    passed = 0
    for identity, fact in expected.items():
        observation = observations.get(identity)
        if observation is not None:
            quote = observation.get('quote')
            if not quote or quote not in output:
                raise ValueError(f'Evidence is not present in output: {identity}')
        if fact.get('in_input') is False:
            category = 'outside_input' if observation is None else 'unsupported_claim'
        elif observation is None:
            category = 'core_omission'
        elif fact['kind'] == 'number':
            category = number_error(fact, observation.get('value'), observation.get('unit'))
        elif observation.get('value') == fact['expected']:
            category = None
        else:
            category = {'certainty': 'certainty_error', 'date': 'date_error'}.get(fact['kind'], 'fact_error')
        if category:
            issues.append({'fact': identity, 'category': category})
        else:
            passed += 1
    graded = sum(f.get('in_input', True) for f in expected.values())
    status = 'fail' if any(i['category'] != 'outside_input' for i in issues) else 'pass'
    return {'status': status, 'passed_facts': passed, 'graded_facts': graded, 'issues': issues}


def save_mock(db_path, run_id, case, response, observations, unsupported=()):
    """Store sanitized mock output and adjudication in a checked test database."""
    path, _ = checked_db(db_path)
    call = flash_input(case)
    output = None
    try:
        if response.status != 200:
            raise InvalidAnswer('http_error')
        output = parse_answer(call, response.data)
    except InvalidAnswer as exc:
        result = {'status': 'held', 'issues': [{'category': str(exc)}]}
    else:
        result = score(case, output, observations, unsupported)
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute(f'PRAGMA application_id = {APPLICATION_ID}')
        db.execute('''CREATE TABLE IF NOT EXISTS dart005_mock_results (
            run_id TEXT, receipt TEXT, input_hash TEXT NOT NULL, prompt_version TEXT NOT NULL,
            prompt_hash TEXT NOT NULL, http_status INTEGER NOT NULL, output TEXT, assessment TEXT NOT NULL,
            reviewer_evidence TEXT NOT NULL,
            PRIMARY KEY (run_id, receipt)
        )''')
        db.execute('INSERT INTO dart005_mock_results VALUES (?,?,?,?,?,?,?,?,?)',
                   (run_id, case['receipt'], case['input_sha256'], PROMPT_VERSION, digest(prompt_for(case)),
                    response.status, output, json.dumps(result, ensure_ascii=False),
                    json.dumps({'observations': observations, 'unsupported': unsupported} if output else {},
                               ensure_ascii=False)))
    return result
