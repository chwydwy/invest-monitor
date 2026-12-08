"""Offline preparation and evaluation for DART-006 Decision importance (no network)."""

import hashlib
import json
from pathlib import Path

from .gemini_contract import InvalidAnswer, decision_call, parse_decision
from .number_trace import trace
from .summary_eval import load_cases


FIXTURES = Path(__file__).with_name('fixtures')
SUMMARIES = FIXTURES / 'dart006_summaries.json'
EXPECTED = FIXTURES / 'dart006_expected.json'
REVIEW_RULE = FIXTURES / 'dart006_review_rule.json'
INPUTS = FIXTURES / 'dart006_inputs.json'
CANDIDATE_SUMMARIES = FIXTURES / 'dart006b_summaries.json'
FLAGS = ('unsupported_number', 'unknown_as_zero')
KIND_LABELS = {'number': '수치', 'date': '날짜', 'time': '시각'}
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


def decision_input(case, summary, numbers=None):
    numbers = verified_numbers(case) if numbers is None else numbers
    lines = [f"[공시] {case['company']} — {case['title']}", '', '[공시 요약]', summary.strip(), '',
             '[Python 검증 수치]']
    lines += [f'- {name}: {value} {unit or ""}'.rstrip() for name, value, unit in numbers] or ['- 없음']
    return '\n'.join(lines)


def decision_request(case, summary, numbers=None):
    return decision_call(decision_input(case, summary, numbers), INSTRUCTIONS, CHOICES)


def load_candidate_summaries(path=CANDIDATE_SUMMARIES):
    """DART-006B1 summaries (and the #16 supplement) for the 22 fixed candidates, unchanged.

    Returns receipt -> {'case', 'summary', 'origin', 'max_output_tokens'} for usable summaries only, in table order.
    """
    inputs = load_inputs()
    rows = json.loads(Path(path).read_text(encoding='utf-8'))['summaries']
    if [row['receipt'] for row in rows] != list(inputs):
        raise ValueError('candidate summaries do not follow the fixed candidates')
    summaries = {}
    for row in rows:
        case = inputs[row['receipt']]
        if case['input_sha256'] != row['input_sha256']:
            raise ValueError(f"summary input mismatch: {row['receipt']}")
        if row['state'] != 'summarized':
            continue
        if not row['output'] or digest(row['output']) != row['output_sha256']:
            raise ValueError(f"summary output hash mismatch: {row['receipt']}")
        summaries[row['receipt']] = {'case': case, 'summary': row['output'], 'origin': row['origin'],
                                     'max_output_tokens': row['max_output_tokens']}
    return summaries


def candidate_numbers(case, summary):
    """Python-verified numbers for a candidate: only supported and supported_converted trace items."""
    return [(KIND_LABELS[item['kind']], item['value'], item['unit'])
            for item in trace(summary, case['input'])['verified']]


def candidate_flags(case, summary):
    counts = trace(summary, case['input'])['counts']
    return {flag: counts[flag] for flag in FLAGS if counts[flag]}


def b2_cases():
    """All Decision cases in B2 order: the 8 DART-005 cases, then candidates #1-22 that have a summary."""
    cases = {}
    for receipt, item in load_summaries().items():
        cases[receipt] = {'case': item['case'], 'summary': item['summary'], 'origin': 'dart005',
                          'numbers': verified_numbers(item['case']), 'flags': {}}
    for receipt, item in load_candidate_summaries().items():
        cases[receipt] = {'case': item['case'], 'summary': item['summary'], 'origin': item['origin'],
                          'numbers': candidate_numbers(item['case'], item['summary']),
                          'flags': candidate_flags(item['case'], item['summary'])}
    return cases


def b2_requests(cases=None):
    cases = b2_cases() if cases is None else cases
    return {receipt: decision_request(item['case'], item['summary'], item['numbers'])
            for receipt, item in cases.items()}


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


BINS = ((0.0, 0.5), (0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.0001))
UNSET_RULE = {'min_confidence': None, 'min_top_probability': None}


def bin_label(value):
    for low, high in BINS:
        if low <= value < high:
            return f'{low:.1f}-{min(high, 1.0):.1f}'
    raise ValueError(f'value out of range: {value}')


def evaluate_rounds(requests, rows, expected, flags=None, rounds=3):
    """B2 report from stored rows (dicts with round, receipt, state, response).

    Per round: the DESIGN 1.7 items from evaluate() with the review rule unset. Across rounds: unstable
    choices, confidence and chosen-probability ranges, correct/incorrect distributions, mismatches and
    flagged cases. No threshold is applied and no rule merges the rounds.
    """
    flags = flags or {}
    per_round, answers = {}, {}
    for round_ in range(1, rounds + 1):
        responses = {}
        for row in rows:
            if row['round'] == round_ and row.get('response') is not None:
                data = row['response']
                responses[row['receipt']] = json.loads(data) if isinstance(data, str) else data
        per_round[round_] = evaluate(requests, responses, expected, UNSET_RULE)
        for receipt, data in responses.items():
            if receipt not in requests:
                continue
            try:
                answers[(receipt, round_)] = parse_decision(data, requests[receipt])
            except (InvalidAnswer, AttributeError, TypeError, ValueError):
                pass
    cases = {}
    distribution = {kind: {outcome: {} for outcome in ('correct', 'incorrect')}
                    for kind in ('confidence', 'chosen_probability')}
    for receipt in requests:
        grade = expected.get(receipt)
        runs = [(r, answers[(receipt, r)]) for r in range(1, rounds + 1) if (receipt, r) in answers]
        choices = [a['choice'] for _, a in runs]
        confidences = [a['confidence'] for _, a in runs]
        chosen = [a['probabilities'][a['choice']] for _, a in runs]
        cases[receipt] = {
            'expected': grade, 'choices': {r: a['choice'] for r, a in runs},
            'answered': len(runs), 'stable': len(runs) == rounds and len(set(choices)) == 1,
            'agreed': sum(c == grade for c in choices),
            'confidence': [min(confidences), max(confidences)] if runs else None,
            'chosen_probability': [min(chosen), max(chosen)] if runs else None,
            'flags': flags.get(receipt, {})}
        if grade is None:
            continue
        for _, a in runs:
            outcome = 'correct' if a['choice'] == grade else 'incorrect'
            for kind, value in (('confidence', a['confidence']),
                                ('chosen_probability', a['probabilities'][a['choice']])):
                label = bin_label(value)
                distribution[kind][outcome][label] = distribution[kind][outcome].get(label, 0) + 1
    mismatches = [{'receipt': r, 'expected': c['expected'],
                   'rounds': {round_: {'choice': a['choice'], 'confidence': a['confidence'],
                                       'probabilities': a['probabilities']}
                              for round_ in range(1, rounds + 1)
                              if (a := answers.get((r, round_))) is not None}}
                  for r, c in cases.items()
                  if c['expected'] is not None and any(ch != c['expected'] for ch in c['choices'].values())]
    return {'prompt_version': PROMPT_VERSION, 'review_rule': 'unset', 'rounds': per_round, 'cases': cases,
            'unstable': [r for r, c in cases.items() if c['answered'] and not c['stable']],
            'distribution': distribution, 'mismatches': mismatches,
            'flagged': {r: cases[r] for r in flags if r in cases},
            'not_requested': sorted(r for r in expected if r not in requests)}


# DART-007A: type criteria appended to the v2 instructions (prompt dart007-decision-v3). v2 stays unchanged.
PROMPT_VERSION_V3 = 'dart007-decision-v3'
CRITERIA = FIXTURES / 'dart007_criteria.json'
CRITERIA_SHA256 = '3102f952341dd547b881afb4e314c0ab8d7eac349c416ab4015a0acb72c9b629'
CRITERIA_HEADER = '[공시 유형별 기준]'


# DART-012B: policy v4 minimal edition (anchors and directions, no numeric cut-offs). v3 stays unchanged; the
# only format difference is that 'other' may carry text (ownership-change, guidance and shelf-supplement filings).
PROMPT_VERSION_V4 = 'dart012-decision-v4'
CRITERIA_V4 = FIXTURES / 'dart012_criteria_v4.json'
CRITERIA_V4_SHA256 = '3e63ab71a0c3f4b32c190f0f9f96bee1c69d5f36875383abdb7492823684c359'


def validate_criteria(data, prompt_version=PROMPT_VERSION_V3):
    from .disclosure_type import CRITERIA_TYPES
    types = data.get('types') if isinstance(data, dict) else None
    if (data.get('prompt_version') != prompt_version or not isinstance(types, dict) or
            set(types) != set(CRITERIA_TYPES) or
            any(not isinstance(v, dict) or not isinstance(v.get('text'), str) or not isinstance(v.get('status'), str)
                for v in types.values()) or (prompt_version == PROMPT_VERSION_V3 and types['other']['text'] != '')):
        raise ValueError('criteria do not match the DART-007 format')
    return data


def load_criteria_v4():
    return load_criteria(CRITERIA_V4, CRITERIA_V4_SHA256, PROMPT_VERSION_V4)


def load_criteria(path=CRITERIA, expected_sha256=CRITERIA_SHA256, prompt_version=PROMPT_VERSION_V3):
    """Frozen criteria (DART-007 v3 by default). The hash is computed on LF line endings and must match."""
    raw = Path(path).read_bytes().replace(b'\r\n', b'\n')
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError('criteria hash differs from the frozen criteria')
    return validate_criteria(json.loads(raw.decode('utf-8')), prompt_version)


def build_decision_instructions(types, criteria):
    """v2 instructions plus one paragraph per classified type, in the given order.

    With only 'other' (or no type with criteria text) the result is the v2 instructions byte for byte.
    """
    known = criteria['types']
    paragraphs = []
    for key in dict.fromkeys(types):
        if key not in known:
            raise ValueError(f'unknown disclosure type: {key}')
        text = known[key]['text'].strip()
        if text and text not in paragraphs:
            paragraphs.append(text)
    if not paragraphs:
        return INSTRUCTIONS
    return INSTRUCTIONS + '\n\n' + CRITERIA_HEADER + '\n' + '\n'.join(paragraphs)


def decision_request_v3(case, summary, numbers, types, criteria):
    return decision_call(decision_input(case, summary, numbers), build_decision_instructions(types, criteria),
                         CHOICES)
