import hashlib
import json
import re
import unittest
from collections import Counter
from unittest.mock import patch

from . import sample_selection as ss
from .test_disclosure_type import EXPECTED


INPUTS = ss.FIXTURES / 'dart007_inputs.json'


def row(receipt, company, title, date='2026-05-01'):
    return {'rcept_no': receipt, 'company': company, 'title': title, 'date': date}


class SyntheticSelectionTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No network in DART-007B0 tests')))

    def test_seeded_order_is_fixed_and_independent_of_input_order(self):
        receipts = [f'2026010100000{i}' for i in range(8)]
        self.assertEqual(ss.seeded_order(receipts), ss.seeded_order(list(reversed(receipts))))
        self.assertNotEqual(ss.seeded_order(receipts), sorted(receipts))

    def test_types_of_limits_other_to_explanations_and_investment_matters(self):
        self.assertEqual(ss.types_of(row('1', 'A', '풍문또는보도에대한해명(미확정)')), ['other'])
        self.assertEqual(ss.types_of(row('1', 'A', '[기재정정]투자판단관련주요경영사항')), ['other'])
        self.assertEqual(ss.types_of(row('1', 'A', '분기보고서')), [])
        self.assertEqual(ss.types_of(row('1', 'A', '[기재정정]분기보고서')), [])
        self.assertEqual(ss.types_of(row('1', 'A', '주요사항보고서(회사합병결정)')), ['restructuring'])

    def test_exclusion_takes_cases_and_same_company_same_base_title(self):
        rows = [row('1', 'A', '단일판매ㆍ공급계약체결'), row('2', 'A', '[기재정정]단일판매ㆍ공급계약체결'),
                row('3', 'A', '신규시설투자등'), row('4', 'B', '단일판매ㆍ공급계약체결')]
        self.assertEqual(ss.excluded_receipts(rows, ['2']), {'1', '2'})

    def test_lanes_unreadable_same_event_and_company_limit(self):
        rows = [row('11', 'A', '주권매매거래정지해제'), row('12', 'B', '주권매매거래정지'),
                row('13', 'C', '주권매매거래정지'), row('21', 'A', '주식소각결정'), row('22', 'A', '현금ㆍ현물배당결정'),
                row('23', 'D', '현금ㆍ현물배당결정')]
        quotas = {'trading_halt': 2, 'treasury_retirement': 1, 'dividend': 1}
        with patch.object(ss, 'QUOTAS', quotas), patch.object(ss, 'MIN_CORRECTIONS', 0):
            picks, log = ss.select(rows, [], unreadable={'12': '뷰어 오류'})
            self.assertEqual([p['receipt'] for p in picks if p['quota_type'] == 'trading_halt'], ['11', '13'])
            self.assertEqual(log['types']['trading_halt']['lanes']['release']['walk'], [['11', 'selected']])
            self.assertIn(['12', 'unreadable: 뷰어 오류'], log['types']['trading_halt']['lanes']['general']['walk'])
            self.assertEqual(Counter(p['company'] for p in picks)['A'], 2)
            self.assertEqual([p['receipt'] for p in picks if p['quota_type'] == 'dividend'], ['23'])
            picks, log = ss.select(rows, [], same_event={'23': '같은 사건'})
            self.assertEqual([p['receipt'] for p in picks if p['quota_type'] == 'dividend'], [])
            self.assertEqual(log['types']['dividend']['shortfall'], 1)

    def test_correction_top_up_replaces_a_non_correction_of_the_same_type(self):
        rows = [row('1', 'A', '신규시설투자등'), row('2', 'B', '신규시설투자등'), row('3', 'C', '[기재정정]신규시설투자등')]
        with patch.object(ss, 'QUOTAS', {'facility_investment': 2}), patch.object(ss, 'MIN_CORRECTIONS', 1):
            order = ss.seeded_order(['1', '2', '3'])
            picks, log = ss.select(rows, [])
            self.assertEqual(sum(p['correction'] for p in picks), 1)
            self.assertEqual(len(picks), 2)
            if '3' in order[:2]:
                self.assertNotIn('replacements', log['corrections'])
            else:
                self.assertEqual(log['corrections']['replacements'][0]['added'], '3')


class FrozenSampleTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No network in DART-007B0 tests')))
        self.candidates = ss.load_candidates()
        self.selection = json.loads(ss.SELECTION.read_text(encoding='utf-8'))
        self.inputs = json.loads(INPUTS.read_text(encoding='utf-8'))

    def test_selection_file_is_reproduced_from_candidates_and_seed(self):
        digest = ss.candidates_sha256()
        self.assertNotIn(b'\r\n', ss.CANDIDATES.read_bytes())
        self.assertNotIn(b'\r\n', ss.SELECTION.read_bytes())
        self.assertNotIn(b'\r\n', INPUTS.read_bytes())
        self.assertEqual(self.selection['candidates_file_sha256'], digest)
        rebuilt = ss.build_selection(self.candidates['rows'], sorted(EXPECTED), digest)
        self.assertEqual(json.loads(json.dumps(rebuilt, ensure_ascii=False)), self.selection)
        self.assertEqual(self.selection['seed'], 20261206)

    def test_sample_has_no_overlap_with_the_thirty_cases_and_respects_rules(self):
        picks = self.selection['picks']
        receipts = [p['receipt'] for p in picks]
        self.assertEqual(len(receipts), 24)
        self.assertEqual(len(set(receipts)), 24)
        self.assertFalse(set(receipts) & set(EXPECTED))
        excluded = ss.excluded_receipts(self.candidates['rows'], sorted(EXPECTED))
        self.assertFalse(set(receipts) & excluded)
        self.assertFalse(set(receipts) & set(ss.SAME_EVENT))
        self.assertLessEqual(max(Counter(p['company'] for p in picks).values()), ss.COMPANY_LIMIT)
        self.assertGreaterEqual(sum(p['correction'] for p in picks), ss.MIN_CORRECTIONS)
        self.assertEqual(Counter(p['quota_type'] for p in picks), Counter(ss.QUOTAS))
        for p in picks:
            self.assertTrue(ss.PERIOD[0] <= p['date'] <= ss.PERIOD[1])
            self.assertIn(p['quota_type'], ss.types_of({'title': p['title']}))

    def test_inputs_are_frozen_for_every_pick_with_hashes(self):
        cases = self.inputs['cases']
        self.assertEqual([c['receipt'] for c in cases], [p['receipt'] for p in self.selection['picks']])
        for case in cases:
            self.assertEqual(hashlib.sha256(case['input'].encode('utf-8')).hexdigest(), case['input_sha256'])
            self.assertTrue(case['sources'])
            for source in case['sources']:
                self.assertRegex(source['html_sha256'], r'^[0-9a-f]{64}$')
                self.assertTrue(source['url'].startswith('https://dart.fss.or.kr/report/viewer.do?rcpNo=' + case['receipt']))
            self.assertEqual(case['viewer'], f'https://dart.fss.or.kr/dsaf001/main.do?rcpNo={case["receipt"]}')
            self.assertFalse(re.search(r'생년월일\s*\|\s*\d', case['input']))
            self.assertFalse(re.search(r'작 성 책 임 자|담당자명|\(전 화\)', case['input']))
            self.assertNotIn('expected', case)
            self.assertNotIn('grade', case)


if __name__ == '__main__':
    unittest.main()
