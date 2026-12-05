"""DART-007B0: rule-based held-out sample selection (no AI, no network).

Candidates are the public DART search rows of the dashboard companies (fixtures/dart007_candidates.json).
Types come from the DART-007A classifier, which is not changed here. Selection uses a fixed seed and never
looks at model output. The procedure is in docs/DART-007B0-TASK.md.
"""

import json
import random
from pathlib import Path

from .disclosure_type import classify, normalized, split_title


FIXTURES = Path(__file__).with_name('fixtures')
CANDIDATES = FIXTURES / 'dart007_candidates.json'
SELECTION = FIXTURES / 'dart007_sample_selection.json'
SEED = 20261206
PERIOD = ('2026-01-01', '2026-12-04')
COMPANY_LIMIT = 2
MIN_CORRECTIONS = 3
QUOTAS = {
    'trading_halt': 2, 'embezzlement_breach': 1, 'dividend': 2, 'treasury_retirement': 1, 'treasury_acquisition': 2,
    'restructuring': 2, 'largest_shareholder_change': 1, 'rights_issue_paid': 2, 'bonus_issue': 1,
    'convertible_bond': 1, 'contract_termination': 2, 'litigation': 1, 'supply_contract': 2,
    'facility_investment': 2, 'acquisition_subsidiary': 1, 'other': 1,
}
# 'other' quota: TASK says "해명·투자판단관련 등". Only these exchange disclosures enter the other pool,
# so periodic reports and ownership filings (also 'other' for the classifier) are not drawn.
OTHER_KEYWORDS = ('해명', '투자판단관련주요경영사항')
HALT_RELEASE = '해제'
MERGER = '회사합병'


def base_key(title):
    return normalized(split_title(title)[0])


def is_correction(title):
    return split_title(title)[2]


def types_of(row):
    types = classify(row['title'])
    if types in (['other'], ['other', 'correction']) or types == ['correction']:
        return ['other'] if any(k in base_key(row['title']) for k in OTHER_KEYWORDS) else []
    return [t for t in types if t in QUOTAS]


def seeded_order(receipts, seed=SEED):
    order = sorted(set(receipts))
    random.Random(seed).shuffle(order)
    return order


def load_candidates(path=CANDIDATES):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def excluded_receipts(rows, case_receipts):
    """The 30 cases and every receipt of the same company with the same base title (original/correction pairs).

    Same company and same base title is wider than one event; it is the conservative reading of "같은 사건의 다른 접수".
    """
    by_receipt = {r['rcept_no']: r for r in rows}
    keys = {(by_receipt[c]['company'], base_key(by_receipt[c]['title'])) for c in case_receipts if c in by_receipt}
    return set(case_receipts) | {r['rcept_no'] for r in rows if (r['company'], base_key(r['title'])) in keys}


def pools(rows):
    result = {t: [] for t in QUOTAS}
    for row in rows:
        for t in types_of(row):
            result[t].append(row['rcept_no'])
    return result


def select(rows, case_receipts, unreadable=None, merger_full=None, same_event=None, seed=SEED):
    """Fill QUOTAS from seeded per-type orders. Returns (picks, log).

    unreadable: {receipt: reason} found when reading the viewer; those are skipped and replaced by the next in order.
    merger_full: receipts of 회사합병 candidates confirmed (from the body) as mergers with a 100% subsidiary.
    same_event: {receipt: reason} for other reports of a DART-005/006 case's event found when reading the body.
    """
    unreadable, merger_full, same_event = unreadable or {}, merger_full or set(), same_event or {}
    by_receipt = {r['rcept_no']: r for r in rows}
    excluded = excluded_receipts(rows, case_receipts)
    pool = pools(rows)
    picks, log, companies = [], {'types': {}, 'corrections': {}}, {}

    def usable(receipt, reasons):
        row = by_receipt[receipt]
        if receipt in excluded:
            reasons.append([receipt, 'excluded_dart005_006'])
        elif receipt in same_event:
            reasons.append([receipt, f'excluded_same_event: {same_event[receipt]}'])
        elif receipt in unreadable:
            reasons.append([receipt, f'unreadable: {unreadable[receipt]}'])
        elif any(p['receipt'] == receipt for p in picks):
            reasons.append([receipt, 'already_selected'])
        elif companies.get(row['company'], 0) >= COMPANY_LIMIT:
            reasons.append([receipt, 'company_limit'])
        else:
            return True
        return False

    def take(receipt, type_key, lane):
        row = by_receipt[receipt]
        picks.append({'receipt': receipt, 'company': row['company'], 'title': row['title'], 'date': row['date'],
                      'quota_type': type_key, 'lane': lane, 'types': classify(row['title']),
                      'correction': is_correction(row['title'])})
        companies[row['company']] = companies.get(row['company'], 0) + 1

    for type_key, quota in QUOTAS.items():
        order = seeded_order(pool[type_key], seed)
        lanes = [('general', order)]
        if type_key == 'trading_halt':
            release = [r for r in order if HALT_RELEASE in base_key(by_receipt[r]['title'])]
            if release:
                lanes = [('release', release), ('general', [r for r in order if r not in release])]
        if type_key == 'restructuring':
            full = [r for r in order if r in merger_full]
            if full:
                lanes = [('merger_100pct_subsidiary', full), ('general', [r for r in order if r not in full])]
        entry = {'candidates': len(order), 'lanes': {}, 'picked': []}
        need = quota
        for index, (lane, lane_order) in enumerate(lanes):
            want = 1 if len(lanes) > 1 and index == 0 else need
            walked = []
            for receipt in lane_order:
                if want == 0:
                    break
                if usable(receipt, walked):
                    take(receipt, type_key, lane)
                    walked.append([receipt, 'selected'])
                    entry['picked'].append(receipt)
                    want -= 1
                    need -= 1
            entry['lanes'][lane] = {'candidates': len(lane_order), 'walk': walked}
        entry['shortfall'] = need
        log['types'][type_key] = entry

    corrections = [p for p in picks if p['correction']]
    extra = []
    if len(corrections) < MIN_CORRECTIONS:
        pool_c = [r for t in QUOTAS for r in pool[t] if is_correction(by_receipt[r]['title'])]
        walked = []
        for receipt in seeded_order(pool_c, seed):
            if len([p for p in picks if p['correction']]) >= MIN_CORRECTIONS:
                break
            type_key = types_of(by_receipt[receipt])[0]
            same = [p for p in picks if p['quota_type'] == type_key and not p['correction']]
            if not same:
                walked.append([receipt, f'no_non_correction_pick_in_{type_key}'])
                continue
            if not usable(receipt, walked):
                continue
            dropped = same[-1]
            picks.remove(dropped)
            companies[dropped['company']] -= 1
            take(receipt, type_key, 'correction_top_up')
            walked.append([receipt, f'selected (replaces {dropped["receipt"]} in {type_key})'])
            extra.append({'added': receipt, 'replaced': dropped['receipt'], 'type': type_key})
        log['corrections'] = {'pool': len(set(pool_c)), 'walk': walked, 'replacements': extra}
    log['corrections']['in_quota_picks'] = len(corrections)
    log['corrections']['final'] = len([p for p in picks if p['correction']])
    return picks, log


# Decisions made while reading bodies (DART-007B0). Each is recorded with its evidence in the selection file.
MERGER_FULL = {
    '20260602000363': '본문: 합병비율 1.0000000 : 0.0000000, "피합병법인 주식을 100% 소유", 회사와의 관계 자회사',
}
SAME_EVENT = {
    '20261203000288': '케이티앤지 자기주식취득결과보고서(2026-12-03). DART-006 #21 케이티앤지 [기재정정]주식소각결정(20261203800503)의 '
                      '정정 사유인 자기주식 취득 완료의 결과보고서로, 취득가액총액 359,999,891,750원이 소각 정정 후 금액과 같다',
}
UNREADABLE = {}
# DART-007B0-REVIEW F2: picks of the first selection that the narrowed rules no longer put in their quota type.
SUPERSEDED = {
    '20260312802313': {'company': '한미약품', 'quota_type': 'dividend',
                       'reason': 'F2: 주주명부폐쇄(기준일) 결정은 배당결정이 아니어서 dividend 규칙에서 빠짐'},
    '20260204800323': {'company': 'DB손해보험', 'quota_type': 'dividend',
                       'reason': 'F2: 주주명부폐쇄(기준일) 결정은 배당결정이 아니어서 dividend 규칙에서 빠짐'},
    '20260909000484': {'company': '한국철강', 'quota_type': 'contract_termination',
                       'reason': 'F2: 자기주식취득 신탁계약 해지는 contract_termination에서 제외(none: 신탁계약해지)'},
    '20260910000403': {'company': '시프트업', 'quota_type': 'contract_termination',
                       'reason': 'F2: 신탁계약해지 결과보고서는 contract_termination에서 제외(none: 신탁계약해지)'},
}


def build_selection(rows, case_receipts, candidates_sha256):
    picks, log = select(rows, case_receipts, UNREADABLE, set(MERGER_FULL), SAME_EVENT)
    return {
        'note': 'DART-007B0 새 표본 선정. 모델 결과 없이 규칙으로 골랐다. 후보는 dart007_candidates.json, 유형은 DART-007A 분류기(변경 없음).',
        'seed': SEED, 'period': list(PERIOD), 'company_limit': COMPANY_LIMIT, 'min_corrections': MIN_CORRECTIONS,
        'quotas': QUOTAS, 'other_keywords': list(OTHER_KEYWORDS),
        'order_rule': '유형별 후보 접수번호를 정렬한 뒤 random.Random(seed).shuffle. 유형마다 같은 시드로 새로 섞는다.',
        'lanes': {'trading_halt': '제목(정규화)에 "해제"가 있는 후보가 있으면 1건은 그 순서에서',
                  'restructuring': '"회사합병" 후보 중 본문으로 100% 자회사 합병임을 확인한 건이 있으면 1건은 그 순서에서. '
                                   '전체 순서의 앞에서부터 본문을 확인해 첫 확인 건에서 멈췄다'},
        'exclusion_rule': 'DART-005·006 30건 접수번호와, 같은 회사·같은 기본 제목의 모든 접수(원공시·정정 짝을 넓게 잡음). '
                          '본문에서 확인한 같은 사건의 다른 접수는 same_event로 따로 제외',
        'candidates_file_sha256': candidates_sha256,
        'excluded_count': len(excluded_receipts(rows, case_receipts)),
        'merger_full': MERGER_FULL, 'same_event': SAME_EVENT, 'unreadable': UNREADABLE,
        'superseded': SUPERSEDED,
        'revision': 'F2(2026-12-06): dividend·contract_termination 규칙을 좁히고 같은 시드·절차로 다시 뽑음. 다른 20건은 그대로',
        'log': log, 'picks': picks,
    }


def candidates_sha256(path=CANDIDATES):
    """SHA-256 of the candidates file with CRLF read as LF (git may convert line endings on checkout)."""
    import hashlib
    return hashlib.sha256(Path(path).read_bytes().replace(b'\r\n', b'\n')).hexdigest()


def write_selection(case_receipts, path=SELECTION):
    doc = build_selection(load_candidates()['rows'], sorted(case_receipts), candidates_sha256())
    Path(path).write_bytes((json.dumps(doc, ensure_ascii=False, indent=1) + '\n').encode('utf-8'))
    return doc
