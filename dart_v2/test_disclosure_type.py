import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import importance_eval as ie
from .disclosure_type import CRITERIA_TYPES, classify, fixture_titles, frequency, load_rules, normalized, split_title
from .summary_eval import load_cases


# Expected types of the 30 DART-005/006 titles (DART-007-TASK table; title-only judgments noted in RESULT).
EXPECTED = {
    '20260609900839': ['supply_contract'],                        # 중앙첨단소재
    '20260807800602': ['facility_investment'],                    # SK하이닉스
    '20260617000461': ['treasury_acquisition'],                   # 와이즈넛
    '20260824800215': ['other'],                                  # LG화학 해명
    '20260527800625': ['facility_investment', 'correction'],      # 한화에어로스페이스 정정
    '20260617000504': ['treasury_acquisition', 'correction'],     # 미래에셋증권 정정 (title names the original type)
    '20261130800288': ['other'],                                  # DL이앤씨 투자판단관련주요경영사항
    '20261123000383': ['restructuring', 'merger_subsidiary_full', 'correction'],  # 케이티스카이라이프 합병 정정 (F1: 조건형 문단)
    '20261204800252': ['supply_contract'],                        # 현대건설
    '20261204800082': ['supply_contract'],                        # 두산퓨얼셀
    '20261102800892': ['contract_termination'],                   # 대웅제약
    '20261203800147': ['supply_contract', 'correction'],          # 한화시스템 정정
    '20261201800658': ['facility_investment'],                    # SK네트웍스
    '20261119800399': ['facility_investment'],                    # LG유플러스
    '20261130901213': ['facility_investment', 'correction'],      # 리노공업 정정
    '20261006000329': ['rights_issue_paid'],                      # 알테오젠
    '20261111000261': ['rights_issue_paid', 'correction'],        # 뷰노 정정
    '20261126000731': ['convertible_bond'],                       # 엘앤에프
    '20260521000101': ['bonus_issue'],                            # 셀트리온
    '20261130800662': ['treasury_retirement'],                    # 카카오
    '20261203800503': ['treasury_retirement', 'correction'],      # 케이티앤지 정정
    '20261204800711': ['acquisition_subsidiary'],                 # 엘에스일렉트릭 타법인주식 취득 (F1: 조건형 문단)
    '20261123000211': ['restructuring', 'merger_subsidiary_full'],  # 한화솔루션 합병 (F1: 조건형 문단)
    '20260326000976': ['restructuring'],                          # 롯데케미칼 분할
    '20261030800708': ['largest_shareholder_change'],             # 롯데렌탈
    '20261021900399': ['trading_halt'],                           # 비나텍
    '20260724900555': ['trading_halt'],                           # 코미코
    '20261014800643': ['embezzlement_breach'],                    # LG디스플레이
    '20261117800549': ['litigation'],                             # 한국자산신탁
    '20261203800636': ['dividend'],                               # CJ대한통운
}
CASE_MARKERS = ('절사', '오기', '서식', '수량', '한도', '시공사', '물적분할', '재해명', 'M17', 'HCN', 'LTE-R')
# Found in the frozen criteria and reported in DART-007A-RESULT: '오기' is in the user-confirmed correction rule
# ("날짜 오기"), '100' is the "완전(100%)" wording. Neither is a company name, receipt or amount of the 30 cases.
KNOWN_FINDINGS = {'markers': {'오기'}, 'numbers': {'100'}}


def titles_by_receipt():
    return {r: t for _, r, t in fixture_titles() if r in EXPECTED}


class DisclosureTypeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No network in DART-007A')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))

    def test_thirty_titles_classify_to_expected_types(self):
        titles = titles_by_receipt()
        self.assertEqual(set(titles), set(EXPECTED))
        for receipt, title in titles.items():
            self.assertEqual(classify(title), EXPECTED[receipt], (receipt, title))

    def test_spacing_dots_prefixes_and_correction_markers_do_not_change_the_type(self):
        variants = ['현금ㆍ현물배당결정', '현금·현물 배당결정', '현금 ・ 현물배당 결정', '(코스피) 샘플 - 현금ㆍ현물배당결정',
                    '샘플 - 현금ㆍ현물배당결정', '현금ㆍ현물배당결정\n']
        for title in variants:
            self.assertEqual(classify(title), ['dividend'], title)
        for prefix in ('[기재정정]', '[기재정정] ', '[ 기재 정정 ]', '(기재정정)', '[첨부정정]'):
            self.assertEqual(classify(prefix + '주요사항보고서(유상증자결정)'), ['rights_issue_paid', 'correction'])
        self.assertEqual(classify('[첨부추가]주요사항보고서(유상증자결정)'), ['rights_issue_paid'])
        self.assertEqual(split_title('샘플 - [첨부추가]주요사항보고서(유상증자결정)'),
                         ('주요사항보고서(유상증자결정)', ['첨부추가'], False))
        for dot in 'ㆍᆞ·・•':
            self.assertEqual(normalized(f'현금{dot} 현물배당결정'), '현금현물배당결정', dot)
        self.assertEqual(classify('[기재정정]투자판단관련주요경영사항'), ['correction'])
        self.assertEqual(classify('분기보고서'), ['other'])
        self.assertEqual(classify(''), ['other'])

    def test_rule_edges(self):
        self.assertEqual(classify('주요사항보고서(유무상증자결정)'), ['rights_issue_paid', 'bonus_issue'])
        self.assertEqual(classify('주권매매거래정지 (회사합병)'), ['trading_halt'])
        self.assertEqual(classify('주요사항보고서(회사분할합병결정)'), ['restructuring'])
        self.assertEqual(classify('[기재정정]타법인 주식 및 출자증권 취득결정'), ['acquisition_subsidiary', 'correction'])
        self.assertEqual(classify('주권매매거래정지해제'), ['trading_halt'])
        self.assertEqual(classify('단일판매ㆍ공급계약해지'), ['contract_termination'])
        self.assertEqual(classify('주요사항보고서(주식분할결정)'), ['other'])
        self.assertEqual(classify('주요사항보고서(교환사채권발행결정)'), ['convertible_bond'])

    def test_f2_dividend_and_contract_termination_are_narrowed(self):
        self.assertEqual(classify('현금ㆍ현물배당결정'), ['dividend'])
        self.assertEqual(classify('현금ㆍ현물배당결정 (분기배당)'), ['dividend'])
        self.assertEqual(classify('[기재정정]현금ㆍ현물배당결정'), ['dividend', 'correction'])
        self.assertEqual(classify('현금ㆍ현물배당을위한주주명부폐쇄(기준일)결정'), ['other'])
        self.assertEqual(classify('주식배당결정'), ['other'])
        self.assertEqual(classify('단일판매ㆍ공급계약해지 (자회사의 주요경영사항)'), ['contract_termination'])
        self.assertEqual(classify('주요사항보고서(자기주식취득신탁계약해지결정)'), ['treasury_acquisition'])
        self.assertEqual(classify('신탁계약해지결과보고서'), ['other'])
        rules = {r['type']: r for r in load_rules()}
        self.assertEqual(rules['contract_termination']['none'], ['신탁계약해지'])

    def test_rules_are_data_and_only_use_criteria_keys(self):
        rules = load_rules()
        self.assertTrue(rules)
        self.assertTrue({r['type'] for r in rules} == set(CRITERIA_TYPES) - {'correction', 'other'})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, 'rules.json')
            path.write_text(json.dumps({'rules': [{'type': 'unknown', 'any': ['x']}]}), encoding='utf-8')
            with self.assertRaises(ValueError):
                load_rules(path)

    def test_frequency_counts_bases_corrections_types_and_unclassified(self):
        report = frequency(fixture_titles())
        self.assertEqual(report['titles'], 34)
        self.assertEqual(report['corrections'], 8)  # 7 of the 30 cases and 1 synthetic RSS item
        self.assertEqual(report['markers'], {'기재정정': 8})
        # 34 titles + 7 corrections beside a type + 2 merger_subsidiary_full beside restructuring (F1)
        self.assertEqual(sum(report['types'].values()), 34 + 7 + 2)
        self.assertEqual(report['types']['supply_contract'], 4)
        self.assertEqual(report['base_titles']['신규시설투자등'], 5)
        self.assertEqual(report['types']['merger_subsidiary_full'], 2)
        self.assertEqual(report['types']['acquisition_subsidiary'], 1)
        self.assertEqual(report['types']['other'], 5)
        self.assertEqual(len(report['unclassified']), 6)


class CriteriaInjectionTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No network in DART-007A')))
        self.criteria = ie.load_criteria()
        self.synthetic = {'prompt_version': ie.PROMPT_VERSION_V3, 'types': {
            key: {'status': '시험', 'text': '' if key == 'other' else f'{key} 기준 문단입니다.'}
            for key in CRITERIA_TYPES}}

    def test_frozen_file_hash_format_and_crlf(self):
        raw = ie.CRITERIA.read_bytes()
        self.assertNotIn(b'\r\n', raw)
        self.assertEqual(set(self.criteria['types']), set(CRITERIA_TYPES))
        with tempfile.TemporaryDirectory() as folder:
            crlf = Path(folder, 'crlf.json')
            crlf.write_bytes(raw.replace(b'\n', b'\r\n'))
            self.assertEqual(ie.load_criteria(crlf), self.criteria)
            changed = Path(folder, 'changed.json')
            changed.write_bytes(raw.replace('일반으로 판단하세요'.encode(), '중요로 판단하세요'.encode(), 1))
            with self.assertRaisesRegex(ValueError, 'hash'):
                ie.load_criteria(changed)
        with self.assertRaises(ValueError):
            ie.validate_criteria(dict(self.synthetic, prompt_version='dart006-decision-v2'))

    def test_other_or_textless_types_keep_v2_instructions_byte_for_byte(self):
        for criteria in (self.criteria, self.synthetic):
            for types in (['other'], [], ['other', 'other']):
                self.assertEqual(ie.build_decision_instructions(types, criteria).encode(), ie.INSTRUCTIONS.encode())
        empty = {'types': {key: {'status': '', 'text': ''} for key in CRITERIA_TYPES}}
        self.assertEqual(ie.build_decision_instructions(['dividend', 'correction'], empty), ie.INSTRUCTIONS)
        self.assertEqual(ie.PROMPT_VERSION, 'dart006-decision-v2')

    def test_type_paragraphs_are_appended_in_order_without_duplicates(self):
        text = ie.build_decision_instructions(['rights_issue_paid', 'correction', 'rights_issue_paid', 'other'],
                                              self.synthetic)
        self.assertEqual(text, ie.INSTRUCTIONS + '\n\n[공시 유형별 기준]\n'
                         'rights_issue_paid 기준 문단입니다.\ncorrection 기준 문단입니다.')
        with self.assertRaises(ValueError):
            ie.build_decision_instructions(['unknown'], self.synthetic)
        call = ie.decision_request_v3({'company': '가상', 'title': '현금배당결정'}, '요약', [], ['dividend'],
                                      self.synthetic)
        body = json.loads(call.body)
        self.assertEqual(body['questions']['importance']['instructions'],
                         ie.INSTRUCTIONS + '\n\n[공시 유형별 기준]\ndividend 기준 문단입니다.')
        self.assertEqual(body['questions']['importance']['criteria'], ie.CHOICES)

    def test_frozen_criteria_hold_no_case_names_receipts_amounts_or_case_expressions(self):
        text = '\n'.join(v['text'] for v in self.criteria['types'].values())
        cases = load_cases()
        inputs = ie.load_inputs()
        names = {c['company'] for c in cases} | {c['company'] for c in inputs.values()}
        receipts = {c['receipt'] for c in cases} | set(inputs)
        units = {'KRW': '원', 'shares': '주', 'percent': '%'}
        amounts = {(f['expected'], units.get(f['unit'], f['unit'])) for c in cases for f in c['facts']
                   if f['kind'] == 'number'}
        for receipt, item in ie.load_candidate_summaries().items():
            amounts |= {(value, unit) for _, value, unit in ie.candidate_numbers(item['case'], item['summary'])
                        if unit in ('원', '주')}
        for name in names | receipts:
            self.assertNotIn(name, text)
        numbers = set(re.findall(r'\d+', text))
        pairs = {(value, unit) for value, unit in re.findall(r'(\d+)\s*(원|주|%)?', text)}
        self.assertEqual(pairs, {('100', '%')})  # "완전(100%)"; the cases' 100 is a 100원 par value
        self.assertFalse(pairs & amounts)
        self.assertFalse([n for n in numbers if len(n) >= 4])
        self.assertEqual(numbers, KNOWN_FINDINGS['numbers'])
        self.assertEqual({m for m in CASE_MARKERS if m in text}, KNOWN_FINDINGS['markers'])


if __name__ == '__main__':
    unittest.main()
