"""Offline preparation and evaluation for DART-006 Decision importance (no network)."""

import hashlib
import json
from pathlib import Path

from .gemini_contract import InvalidAnswer, decision_call, parse_decision
from .summary_eval import load_cases


FIXTURES = Path(__file__).with_name('fixtures')
SUMMARIES = FIXTURES / 'dart006_summaries.json'
EXPECTED = FIXTURES / 'dart006_expected.json'
REVIEW_RULE = FIXTURES / 'dart006_review_rule.json'
INPUTS = FIXTURES / 'dart006_inputs.json'
PROMPT_VERSION = 'dart006-decision-v2'
GRADES = ('exclude', 'normal', 'critical')

INSTRUCTIONS = """개인 투자자에게 이 공시를 알릴지와 얼마나 눈에 띄게 알릴지 고르세요.
입력의 공시 요약과 Python이 검증한 수치만 근거로 판단하고, 입력에 없는 사실·전망을 추정하지 마세요.
다음 질문을 함께 보세요: 매출·이익에 영향이 있는가, 현금흐름·재무구조에 유의미한 변화가 있는가, 기업가치 평가에 영향이 있는가, 기존 투자 가정이 달라지는가, 주주가치(희석·환원·지배구조)에 중요한 변화가 있는가, 새 사업 기회나 위험이 생기는가, 반복이 아닌 실질적 신규 정보인가, 즉시 확인해야 할 만큼 긴급한가.
법률상 공시 의무가 있다는 사실만으로 중요하다고 보지 마세요.
정정공시는 원공시의 중요성을 따르지 말고 정정 전후의 실질 차이가 투자 판단을 바꿀 만큼 큰지로 판단하세요.
선정·검토·결정·체결·완료 같은 확정 단계의 차이를 구분하세요."""

CHOICES = {
    'exclude': '알림 제외: 투자 판단에 영향이 없거나 행정적·형식적 성격의 공시다.',
    'normal': '일반: 투자자가 알아 둘 만한 정보지만 실적·재무·기업가치·투자 가정을 즉시 바꿀 정도는 아니다. 공시 목록에 표시한다.',
    'critical': '매우 중요: 실적·현금흐름·재무구조·기업가치·주주가치·지배구조나 기존 투자 가정에 큰 변화를 줄 수 있어 즉시 확인해야 한다. 요약 화면 노출 후보다.',
}


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def load_summaries(path=SUMMARIES):
    cases = {case['receipt']: case for case in load_cases()}
    rows = json.loads(Path(path).read_text(encoding='utf-8'))['summaries']
    summaries = {}
    for row in rows:
        case = cases.get(row['receipt'])
        if case is None or case['input_sha256'] != row['input_sha256']:
            raise ValueError(f"summary input mismatch: {row['receipt']}")
        if digest(row['output']) != row['output_sha256']:
            raise ValueError(f"summary output hash mismatch: {row['receipt']}")
        summaries[row['receipt']] = {'case': case, 'summary': row['output']}
    return summaries


def load_inputs(path=INPUTS):
    """DART-006B0 fixed inputs for the added candidates; every hash is re-checked."""
    cases = json.loads(Path(path).read_text(encoding='utf-8'))['cases']
    inputs = {}
    for case in cases:
        receipt = case['receipt']
        if receipt in inputs or not case['viewer'].endswith(f'rcpNo={receipt}'):
            raise ValueError(f'input receipt mismatch: {receipt}')
        if not case['input'].strip() or digest(case['input']) != case['input_sha256']:
            raise ValueError(f'input hash mismatch: {receipt}')
        if not case['sources'] or any(f'rcpNo={receipt}&' not in s['url'] or not s['read_at_kst'] or
                                      len(s['html_sha256']) != 64 for s in case['sources']):
            raise ValueError(f'input source mismatch: {receipt}')
        inputs[receipt] = case
    return inputs


def verified_numbers(case):
    return [(fact['id'], fact['expected'], fact.get('unit')) for fact in case['facts']
            if fact['kind'] == 'number']


def decision_input(case, summary):
    numbers = verified_numbers(case)
    lines = [f"[공시] {case['company']} — {case['title']}", '', '[공시 요약]', summary.strip(), '',
             '[Python 검증 수치]']
    lines += [f'- {name}: {value} {unit or ""}'.rstrip() for name, value, unit in numbers] or ['- 없음']
    return '\n'.join(lines)


def decision_request(case, summary):
    return decision_call(decision_input(case, summary), INSTRUCTIONS, CHOICES)


def load_expected(path=EXPECTED):
    data = json.loads(Path(path).read_text(encoding='utf-8'))['expected']
    for receipt, item in data.items():
        if item['grade'] not in (None, *GRADES):
            raise ValueError(f'invalid expected grade: {receipt}')
    return {receipt: item['grade'] for receipt, item in data.items()}


def load_review_rule(path=REVIEW_RULE):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    rule = {}
    for key in ('min_confidence', 'min_top_probability'):
        value = data.get(key)
        if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1):
            raise ValueError(f'invalid review threshold: {key}')
        rule[key] = value
    return rule


def needs_review(answer, rule):
    reasons = []
    if rule['min_confidence'] is not None and answer['confidence'] < rule['min_confidence']:
        reasons.append('low_confidence')
    top = answer['probabilities'][answer['choice']]
    if rule['min_top_probability'] is not None and top < rule['min_top_probability']:
        reasons.append('low_top_probability')
    return reasons


def evaluate(requests, responses, expected, rule):
    """requests: receipt -> Call, responses: receipt -> stored response data (mock or recorded)."""
    matrix = {e: {p: 0 for p in GRADES} for e in GRADES}
    report = {'prompt_version': PROMPT_VERSION,
              'review_rule': 'unset' if all(v is None for v in rule.values()) else rule,
              'unlabeled': [], 'missing': [], 'invalid': [], 'review': [],
              'critical_misses': [], 'false_alarms': [], 'scored': 0, 'agreed': 0}
    for receipt in sorted(expected):
        grade = expected[receipt]
        if grade is None:
            report['unlabeled'].append(receipt)
            continue
        if receipt not in responses or receipt not in requests:
            report['missing'].append(receipt)
            continue
        try:
            answer = parse_decision(responses[receipt], requests[receipt])
        except (InvalidAnswer, AttributeError, TypeError, ValueError) as error:
            report['invalid'].append({'receipt': receipt, 'reason': str(error)})
            continue
        reasons = needs_review(answer, rule)
        if reasons:
            report['review'].append({'receipt': receipt, 'expected': grade, 'choice': answer['choice'],
                                     'reasons': reasons})
            continue
        choice = answer['choice']
        matrix[grade][choice] += 1
        report['scored'] += 1
        report['agreed'] += choice == grade
        if grade == 'critical' and choice != 'critical':
            report['critical_misses'].append({'receipt': receipt, 'choice': choice})
        if grade != 'critical' and choice == 'critical':
            report['false_alarms'].append({'receipt': receipt, 'expected': grade})
    excluded = {g: {'missing': 0, 'invalid': 0, 'review': 0} for g in GRADES}
    report['critical_excluded'] = []
    for reason in ('missing', 'invalid', 'review'):
        for item in report[reason]:
            receipt = item if isinstance(item, str) else item['receipt']
            excluded[expected[receipt]][reason] += 1
            if expected[receipt] == 'critical':
                report['critical_excluded'].append({'receipt': receipt, 'reason': reason})
    report['excluded_by_grade'] = excluded
    report['agreement'] = report['agreed'] / report['scored'] if report['scored'] else None
    report['confusion'] = matrix
    return report
