import hashlib
import json
import re
import unittest
from collections import Counter

from dart_v2 import sample_selection as ss
from dart_v2 import sample_selection_010 as s

INPUTS = s.FIXTURES / 'dart010_inputs.json'
SELECTION_SHA256 = '2f6944cc556937eeccf67fdf63bd03d9fc63a0541087a362c9bbd2db538165f9'
INPUTS_SHA256 = '2b5742aecc2c4357e139e6582c52de8252f44bbf46851717a52ac15ef644a437'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SelectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = s.load_rows()
        cls.used = s.used_receipts()
        cls.stored = s.load_selection()
        cls.picks = cls.stored['picks']

    def test_fixture_hash(self):
        self.assertEqual(digest(s.SELECTION), SELECTION_SHA256)

    def test_selection_is_reproducible(self):
        built = s.build_selection(self.rows, self.used, self.stored['unreadable'])
        self.assertEqual(json.loads(json.dumps(built, ensure_ascii=False)), self.stored)
        self.assertEqual(self.stored['unreadable'], s.UNREADABLE)

    def test_no_overlap_with_used_cases_originals_and_chains(self):
        receipts = {p['receipt'] for p in self.picks}
        self.assertEqual(len(self.used), 69)  # 54 cases + 11 originals + 4 intermediate corrections
        self.assertEqual(receipts & self.used, set())
        self.assertEqual(receipts & ss.excluded_receipts(self.rows, self.used), set())
        relations = json.loads(s.RELATIONS.read_text(encoding='utf-8'))['cases']
        originals = {c['expected']['corrects_document_id'] for c in relations}
        self.assertEqual(len(originals), 11)
        self.assertEqual(receipts & originals, set())

    def test_quotas_and_earnings(self):
        counts = Counter(p['quota_type'] for p in self.picks)
        for type_key, quota in s.QUOTAS.items():
            self.assertEqual(counts[type_key], quota, type_key)
        earnings = self.stored['log']['types'][s.EARNINGS]
        self.assertEqual((earnings['candidates'], earnings['shortfall'], counts[s.EARNINGS]), (0, 2, 0))
        self.assertEqual(len(self.picks), sum(s.QUOTAS.values()))
        self.assertEqual(len(self.picks), 58)

    def test_corrections_and_company_limit(self):
        self.assertGreaterEqual(sum(p['correction'] for p in self.picks), s.MIN_CORRECTIONS)
        self.assertLessEqual(max(Counter(p['company'] for p in self.picks).values()), s.COMPANY_LIMIT)
        self.assertEqual(len({p['receipt'] for p in self.picks}), len(self.picks))

    def test_earnings_router_finds_a_known_title(self):
        rows = [{'rcept_no': '20990101000009', 'company': '샘플전자', 'filer': '샘플전자',
                 'title': '연결재무제표기준영업(잠정)실적(공정공시)'}]
        self.assertEqual(s.earnings_pool(rows), ['20990101000009'])


class InputsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = json.loads(INPUTS.read_text(encoding='utf-8'))
        cls.picks = s.load_selection()['picks']

    def test_fixture_hash_and_selection_link(self):
        self.assertEqual(digest(INPUTS), INPUTS_SHA256)
        self.assertEqual(self.doc['selection_sha256'], SELECTION_SHA256)

    def test_cases_follow_picks_and_hashes_recompute(self):
        cases = self.doc['cases']
        self.assertEqual([c['receipt'] for c in cases], [p['receipt'] for p in self.picks])
        for case in cases:
            with self.subTest(receipt=case['receipt']):
                self.assertEqual(hashlib.sha256(case['input'].encode('utf-8')).hexdigest(), case['input_sha256'])
                self.assertTrue(case['input'].strip())
                self.assertTrue(case['sources'])
                for src in case['sources']:
                    self.assertRegex(src['html_sha256'], r'^[0-9a-f]{64}$')
                    self.assertTrue(src['url'].startswith('https://dart.fss.or.kr/report/viewer.do?rcpNo=' + case['receipt']))
                    self.assertRegex(src['read_at_kst'], r'\+09:00$')

    def test_no_html_and_no_personal_lines(self):
        for case in self.doc['cases']:
            self.assertIsNone(re.search(r'<(table|tr|td|div|html)\b', case['input'], re.I), case['receipt'])
            self.assertIsNone(re.search(r'생년월일\s*\|\s*\d{6,8}', case['input']), case['receipt'])

    def test_corrections_carry_relation_and_both_families(self):
        for case in self.doc['cases']:
            with self.subTest(receipt=case['receipt']):
                if not case['correction']:
                    self.assertNotIn('relation', case)
                    continue
                rel = case['relation']
                self.assertEqual(rel['correction_document_id'], case['receipt'])
                self.assertIn(rel['status'], ('confirmed', 'candidate', 'unresolved'))
                if rel['status'] == 'confirmed':
                    self.assertIsNotNone(rel['corrects_document_id'])
                    self.assertIsNotNone(case['original_family'])
                    self.assertIn(case['receipt'], [v['receipt'] for v in case['original_family']['versions']])
                    self.assertEqual(len(rel['evidence']), 2)
                else:
                    self.assertIsNone(rel['corrects_document_id'])


if __name__ == '__main__':
    unittest.main()
