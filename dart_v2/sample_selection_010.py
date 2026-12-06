"""DART-010-0: rule-based held-out sample for the end-to-end test (no AI, no network).

Same candidate pool (fixtures/dart007_candidates.json) and the same helpers as DART-007B0
(sample_selection.types_of, seeded_order, excluded_receipts); the classifier and rule files are not changed.
New here: seed 20261207, the 010 quotas, at least 10 corrections, the DART-003 earnings router for the
preliminary-earnings quota, and exclusion of everything already used (54 cases, their originals/corrections,
the DART-009B version chains). Selection never looks at model output and never skips a candidate by choice;
only receipts the viewer cannot serve are replaced, with the reason recorded (UNREADABLE).
"""
import hashlib
import json
from pathlib import Path

from . import sample_selection as ss
from .disclosure_type import classify
from .earnings import Targets, classify as route_earnings

FIXTURES = Path(__file__).with_name('fixtures')
SELECTION = FIXTURES / 'dart010_sample_selection.json'
CANDIDATES_SHA256 = 'd13e9e876706114439ac8807d5a9aeb456132f9c22bb87205b7a6873db14e9b3'
RELATIONS = FIXTURES / 'dart009b_relations.json'
SEED = 20261207
COMPANY_LIMIT = 2
MIN_CORRECTIONS = 10
QUOTAS = {
    'trading_halt': 4, 'embezzlement_breach': 3, 'dividend': 4, 'treasury_retirement': 2, 'treasury_acquisition': 4,
    'restructuring': 5, 'largest_shareholder_change': 3, 'rights_issue_paid': 4, 'bonus_issue': 2,
    'convertible_bond': 3, 'contract_termination': 4, 'litigation': 3, 'supply_contract': 5,
    'facility_investment': 6, 'acquisition_subsidiary': 3, 'other': 3,
}
EARNINGS = 'preliminary_earnings'
EARNINGS_QUOTA = 2
# Receipts the public viewer could not serve while fixing inputs: {receipt: reason}. Filled only from reading.
UNREADABLE = {}


def load_rows(path=ss.CANDIDATES):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != CANDIDATES_SHA256:
        raise ValueError('dart007_candidates.json differs from the frozen file')
    return json.loads(raw.decode('utf-8'))['rows']


def used_receipts():
    """The 54 analysed cases, the 11 DART-009B originals and every receipt of their version chains."""
    from . import decision_compare as dc
    used = set(dc.new_cases()) | set(dc.old_cases())
    for case in json.loads(RELATIONS.read_text(encoding='utf-8'))['cases']:
        used |= {v['receipt'] for v in case['correction_family'] + case['original_family']}
    return used


def earnings_targets(rows):
    """A catalog of the pool's companies so the DART-003 router can check reporter and submitter."""
    companies = {}
    for row in rows:
        companies.setdefault(row['company'], {'company_id': row['company'], 'name': row['company'], 'aliases': []})
    return Targets(list(companies.values()))


def earnings_pool(rows):
    targets = earnings_targets(rows)
    pool = []
    for row in rows:
        item = {'item_key': f"dart:{row['rcept_no']}", 'receipt_no': row['rcept_no'],
                'title_original': f"{row['company']} - {row['title']}", 'creator_original': row['filer']}
        state, _, _ = route_earnings(item, targets)
        if state == 'queued':
            pool.append(row['rcept_no'])
    return pool


def select(rows, used, unreadable=None, seed=SEED):
    unreadable = unreadable or {}
    by_receipt = {r['rcept_no']: r for r in rows}
    excluded = ss.excluded_receipts(rows, used)
    pool = ss.pools(rows)
    pool[EARNINGS] = earnings_pool(rows)
    quotas = dict(QUOTAS, **{EARNINGS: EARNINGS_QUOTA})
    picks, companies = [], {}
    log = {'types': {}, 'corrections': {}}

    def usable(receipt, walked):
        row = by_receipt[receipt]
        if receipt in used:
            walked.append([receipt, 'excluded_used'])
        elif receipt in excluded:
            walked.append([receipt, 'excluded_same_company_title'])
        elif receipt in unreadable:
            walked.append([receipt, f'unreadable: {unreadable[receipt]}'])
        elif any(p['receipt'] == receipt for p in picks):
            walked.append([receipt, 'already_selected'])
        elif companies.get(row['company'], 0) >= COMPANY_LIMIT:
            walked.append([receipt, 'company_limit'])
        else:
            return True
        return False

    def take(receipt, type_key, lane):
        row = by_receipt[receipt]
        picks.append({'receipt': receipt, 'company': row['company'], 'title': row['title'], 'date': row['date'],
                      'quota_type': type_key, 'lane': lane, 'types': classify(row['title']),
                      'correction': ss.is_correction(row['title'])})
        companies[row['company']] = companies.get(row['company'], 0) + 1

    for type_key, quota in quotas.items():
        order = ss.seeded_order(pool[type_key], seed)
        walked, need = [], quota
        for receipt in order:
            if need == 0:
                break
            if usable(receipt, walked):
                take(receipt, type_key, 'general')
                walked.append([receipt, 'selected'])
                need -= 1
        log['types'][type_key] = {'quota': quota, 'candidates': len(order), 'walk': walked, 'shortfall': need}

    in_quota = sum(p['correction'] for p in picks)
    replacements, walked = [], []
    pool_c = sorted({r for t in QUOTAS for r in pool[t] if ss.is_correction(by_receipt[r]['title'])})
    if in_quota < MIN_CORRECTIONS:
        for receipt in ss.seeded_order(pool_c, seed):
            if sum(p['correction'] for p in picks) >= MIN_CORRECTIONS:
                break
            type_key = ss.types_of(by_receipt[receipt])[0]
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
            walked.append([receipt, f"selected (replaces {dropped['receipt']} in {type_key})"])
            replacements.append({'added': receipt, 'replaced': dropped['receipt'], 'type': type_key})
    log['corrections'] = {'pool': len(pool_c), 'in_quota_picks': in_quota, 'walk': walked,
                          'replacements': replacements, 'final': sum(p['correction'] for p in picks)}
    return picks, log


def build_selection(rows, used, unreadable=None):
    unreadable = UNREADABLE if unreadable is None else unreadable
    picks, log = select(rows, used, unreadable)
    return {
        'note': 'DART-010-0 표본 선정(held-out). 모델 결과 없이 규칙과 시드로 골랐다. 후보는 dart007_candidates.json, '
                '유형은 DART-007A 분류기, 잠정실적은 DART-003 분류기(둘 다 변경 없음). 등급은 넣지 않는다.',
        'seed': SEED, 'company_limit': COMPANY_LIMIT, 'min_corrections': MIN_CORRECTIONS,
        'quotas': dict(QUOTAS, **{EARNINGS: EARNINGS_QUOTA}), 'other_keywords': list(ss.OTHER_KEYWORDS),
        'candidates_sha256': CANDIDATES_SHA256, 'candidate_rows': len(rows),
        'order_rule': '유형별 후보 접수번호를 정렬한 뒤 random.Random(seed).shuffle. 유형마다 같은 시드로 새로 섞어 앞에서부터 뽑는다.',
        'exclusion_rule': '분석한 54건, 009B 원공시 11건, 009B 판본 목록의 모든 접수번호(used), 그리고 그와 같은 회사·같은 기본 제목의 접수(007B0 규칙).',
        'earnings_rule': '후보 행을 "회사 - 제목"과 제출인으로 DART-003 earnings.classify에 넣어 queued가 된 행. 대상 목록은 후보 풀의 회사 이름.',
        'used_receipts': len(used), 'unreadable': unreadable,
        'picks': picks, 'log': log,
    }


def load_selection(path=SELECTION):
    return json.loads(Path(path).read_text(encoding='utf-8'))
