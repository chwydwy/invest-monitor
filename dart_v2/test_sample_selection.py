import hashlib
import json
import re
import unittest
from collections import Counter
from unittest.mock import patch

from . import sample_selection as ss
from .test_disclosure_type import EXPECTED


INPUTS = ss.FIXTURES / 'dart007_inputs.json'
# The 20 picks kept by F2, with the input SHA-256 frozen in DART-007B0 (d3e2c4d). They must not change.
KEPT_INPUTS = {
    '20260929800185': 'ea9e098d0317c1a3b21a7f122436dbca7aab9b0e6e4c8f925014086815726d74',
    '20260512900980': 'c3d4763780f5389d297ea262b9b085c168b9dea5c9e168a51943aad559ccb085',
    '20260508801104': 'aac55941bb43a86f98fb3766058816e764f8409a14ef79c22fd59b133c2b204a',
    '20260420800615': 'd48d512adda43b433419fc4299eddba0bd7903b3e87391e63a959fe63ddf2c81',
    '20261112000083': 'e7bac2ef1823f9389a72dd1ed49b529fbd567dc8b1e1af7c3f91788b716b10c3',
    '20261028000423': '88822483326c636cb97e71288efcf13c08605d51d0025b455880cf6313651627',
    '20260602000363': '0a3b59ea49ee347e9fd530ba0cc0eda1ee86e6a8a9984c227fa2b166da645fc8',
    '20260825000424': '832e14c80ae1f4c1058505e0c768eaa2784fde24662d808f43efe70b8cfe557c',
    '20260901800102': 'a43239e96ad749e97efce57db6244abab05ba1e4f396dee2c8c2b5a385c27730',
    '20260320801902': '6e9e7ae7ad00f5ff33acb59a0ec7fb7f454acf1c4b73f902cae2e640b1a2706f',
    '20260202801571': 'd2d9ee189709992bdd5a24daf39f88b87355f80576df52ba083623f6863a7b55',
    '20260723000062': '195328d434ed617e16b514fcefc443424cb26d700717c6a80fe43fdb10839d6d',
    '20261109000003': '23fd436bc492a365cc92fec800ebe2b6ed1559176a23c9351e9649ef4287aa75',
    '20260130800370': 'e45615feb4405d88e5ee9c45c766c8d0121b82acfd91fffb9264614a9d5e49ea',
    '20260929800544': 'b16d9214f8da08e65f4a985801accf2fb9d8d398fdfe9d952e0395bb353ef19e',
    '20260116900548': 'b2cfe27992ca717b7c59d95858b74e6e4bf8dcc243501dd823a7bdaa5f14b3e7',
    '20260422800818': 'fcf8fdba4629907458eb1ee43483bc65cad33b806a874c43c609b6f5d4bed2ea',
    '20261130800418': 'be7836c29f202aaecb5bd5afbdb5b1e25743085ff79180247cd0e37eff573d38',
    '20260910800627': 'f6d2a0b39ebbef48d24d713e9b221a72c0feda73df08b9da346bcd58b0418b9a',
    '20260401801656': '4ecde706557f230d26abf66df9fa72988455496671940c0096333d59b09dacdc',
}
F2_NEW = {'20260729800512': 'dividend', '20260128800588': 'dividend',
          '20260413800913': 'contract_termination', '20260417800665': 'contract_termination'}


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

    def test_f2_keeps_twenty_picks_and_replaces_only_four(self):
        picks = {p['receipt']: p for p in self.selection['picks']}
        self.assertEqual(set(picks), set(KEPT_INPUTS) | set(F2_NEW))
        self.assertEqual({r: picks[r]['quota_type'] for r in F2_NEW}, F2_NEW)
        self.assertEqual(set(self.selection['superseded']), set(ss.SUPERSEDED))
        self.assertFalse(set(ss.SUPERSEDED) & set(picks))
        for receipt, item in ss.SUPERSEDED.items():
            row = next(r for r in self.candidates['rows'] if r['rcept_no'] == receipt)
            self.assertNotIn(item['quota_type'], ss.types_of(row))
        inputs = {c['receipt']: c for c in self.inputs['cases']}
        for receipt, digest in KEPT_INPUTS.items():
            self.assertEqual(inputs[receipt]['input_sha256'], digest)
        for receipt in F2_NEW:
            self.assertEqual(inputs[receipt]['types'], picks[receipt]['types'])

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
