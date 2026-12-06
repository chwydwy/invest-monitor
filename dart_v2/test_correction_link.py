import copy
import hashlib
import html
import json
import unittest
from pathlib import Path

from dart_v2 import correction_link as cl

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'dart009b_relations.json'
FIXTURE_SHA256 = 'eb889ed7470c7b2793dbe2ef2ec6b45cb549b776348d63ab026a9a6908e077a0'

# DART-009A-RESULT 1.4: correction -> (original, intermediate corrections in ascending receipt order)
RESULT_TABLE = {
    '20260202801571': ('20251216801826', []),
    '20261109000003': ('20261106000482', []),
    '20260116900548': ('20240401901120', ['20250602900183']),
    '20261130800418': ('20250620800077', []),
    '20260527800625': ('20240925800384', []),
    '20260617000504': ('20260617000479', []),
    '20261123000383': ('20261119000322', []),
    '20261203800147': ('20261203800125', []),
    '20261130901213': ('20241108900264', ['20261110900420']),
    '20261111000261': ('20260828001315', ['20260929000430', '20261015000277']),
    '20261203800503': ('20260922800292', []),
}


def family_html(versions, head='<html>\n<body>\n'):
    """A mock viewer page: the select#family element with one option per (receipt, label[, selected])."""
    opts = ''.join(
        f'<option value="rcpNo={v["receipt"]}"{" selected" if v.get("selected") else ""}>'
        f'{html.escape(v["label"]).replace(" ", "&nbsp; ", 1)}</option>\n' for v in versions)
    return f'{head}<select id="family" name="family">\n<option value="null">+본문선택+</option>\n{opts}</select>\n</body>'


def v(receipt, correction=False, title='단일판매ㆍ공급계약체결'):
    date = f'{receipt[:4]}.{receipt[4:6]}.{receipt[6:8]}'
    return {'receipt': receipt, 'label': f'{date} {"[정정] " if correction else ""}{title}'}


def fam(*versions):
    return cl.parse_family(family_html(versions))


def evidence(receipt):
    return {'source': 'dart_viewer_family', 'url': f'https://dart.fss.or.kr/dsaf001/main.do?rcpNo={receipt}',
            'read_at_utc': '2026-12-06T00:00:00Z', 'html_sha256': '0' * 64, 'element': cl.ELEMENT, 'line': 1}


def confirmed(correction, original, prior=()):
    return {'correction_document_id': correction, 'status': 'confirmed', 'hold_reason': None,
            'corrects_document_id': original, 'prior_revisions': list(prior), 'candidates': [],
            'reason_text': None, 'evidence': [], 'checks': {}, 'warnings': []}


def held(correction, status='unresolved', reason='family_missing', candidates=()):
    return {'correction_document_id': correction, 'status': status, 'hold_reason': reason,
            'corrects_document_id': None, 'prior_revisions': [], 'candidates': list(candidates),
            'reason_text': None, 'evidence': [], 'checks': {}, 'warnings': []}


def load_fixture():
    if hashlib.sha256(FIXTURE.read_bytes()).hexdigest() != FIXTURE_SHA256:
        raise AssertionError('dart009b_relations.json differs from the frozen file')
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


class ParseFamilyTest(unittest.TestCase):
    def test_reads_versions_and_skips_null(self):
        f = fam(v('20260102000002', True), v('20260101000001'))
        self.assertIsNone(f['error'])
        self.assertEqual([(x['receipt'], x['is_correction'], x['date_text']) for x in f['versions']],
                         [('20260102000002', True, '2026.01.02'), ('20260101000001', False, '2026.01.01')])
        self.assertEqual(f['versions'][1]['title'], '단일판매ㆍ공급계약체결')

    def test_line_number_of_element(self):
        self.assertEqual(cl.parse_family(family_html([v('20260101000001')], head='a\nb\nc\n'))['line'], 4)

    # structure fingerprints (DESIGN 3.2-9, DART-009A-REVIEW 3 #5)
    def test_element_missing(self):
        self.assertEqual(cl.parse_family('<select id="other"><option value="rcpNo=20260101000001">x</option></select>')['error'],
                         'family_missing')

    def test_option_value_broken(self):
        page = '<select id="family"><option value="20260101000001">2026.01.01 제목</option></select>'
        self.assertEqual(cl.parse_family(page)['error'], 'family_format')

    def test_option_label_broken(self):
        page = '<select id="family"><option value="rcpNo=20260101000001">제목만</option></select>'
        self.assertEqual(cl.parse_family(page)['error'], 'family_format')

    def test_only_null_placeholder(self):
        page = '<select id="family"><option value="null">+본문선택+</option></select>'
        self.assertEqual(cl.parse_family(page)['error'], 'family_format')


class JudgeTest(unittest.TestCase):
    C, O = '20260202000002', '20260101000001'

    def test_confirmed_two_way(self):
        j = cl.judge(self.C, fam(v(self.C, True), v(self.O)), fam(v(self.C, True), v(self.O)))
        self.assertEqual((j['status'], j['original'], j['reason']), ('confirmed', self.O, None))

    def test_unresolved_when_page_unrecognised(self):
        for page, reason in (('<p>none</p>', 'family_missing'),
                             ('<select id="family"><option value="x">y</option></select>', 'family_format')):
            j = cl.judge(self.C, cl.parse_family(page))
            self.assertEqual((j['status'], j['reason'], j['candidates']), ('unresolved', reason, []))

    def test_unresolved_without_original_version(self):
        j = cl.judge(self.C, fam(v(self.C, True), v('20260115000003', True)))
        self.assertEqual((j['status'], j['reason']), ('unresolved', 'no_original_version'))

    def test_unresolved_when_correction_not_listed(self):
        j = cl.judge(self.C, fam(v(self.O)))
        self.assertEqual((j['status'], j['reason']), ('unresolved', 'correction_not_listed'))

    def test_candidate_with_two_originals(self):  # DESIGN 3.2-9
        j = cl.judge(self.C, fam(v(self.C, True), v(self.O), v('20251201000009')))
        self.assertEqual((j['status'], j['reason'], j['candidates']),
                         ('candidate', 'multiple_originals', ['20251201000009', self.O]))
        self.assertIsNone(j['original'])

    def test_candidate_when_two_way_fails(self):  # DESIGN 3.2-9
        j = cl.judge(self.C, fam(v(self.C, True), v(self.O)), fam(v(self.O)))
        self.assertEqual((j['status'], j['reason'], j['candidates']), ('candidate', 'reverse_mismatch', [self.O]))

    def test_candidate_when_original_page_missing_or_unread(self):
        self.assertEqual(cl.judge(self.C, fam(v(self.C, True), v(self.O)))['reason'], 'original_not_read')
        j = cl.judge(self.C, fam(v(self.C, True), v(self.O)), cl.parse_family('<p/>'))
        self.assertEqual((j['status'], j['reason']), ('candidate', 'original_family_missing'))

    def test_prior_revisions_ascending_between_original_and_correction(self):
        later = '20260301000004'
        f = fam(v(later, True), v(self.C, True), v('20260115000003', True), v('20260110000002', True), v(self.O))
        j = cl.judge(self.C, f, f)
        self.assertEqual(j['prior_revisions'], ['20260110000002', '20260115000003'])


class BuildRelationTest(unittest.TestCase):
    C, O = '20260202000002', '20260101000001'

    def judged(self, original_family=True):
        f = fam(v(self.C, True), v(self.O))
        return cl.judge(self.C, f, f if original_family else None)

    def test_confirmed_payload(self):
        p = cl.build_relation(self.C, self.judged(), reason_text='단순 오기재',
                              evidence=[evidence(self.C), evidence(self.O)], body_original_date='2026-01-01')
        self.assertEqual((p['status'], p['corrects_document_id'], p['hold_reason']), ('confirmed', self.O, None))
        self.assertEqual(p['checks'], {'body_original_date': '2026-01-01', 'body_date_matches_receipt': True})
        self.assertEqual(p['warnings'], [])
        r = cl.record(p)
        self.assertEqual((r['record_type'], r['producer_record_id'], r['revision']),
                         ('disclosure_relation', f'{self.C}:corrects', 1))

    def test_held_payload_has_no_original_and_is_not_exported(self):
        p = cl.build_relation(self.C, self.judged(original_family=False))
        self.assertEqual((p['status'], p['corrects_document_id'], p['candidates']), ('candidate', None, [self.O]))
        r = cl.record(p)
        self.assertEqual((r['record_type'], r['export']), ('relation_hold', False))
        self.assertNotIn('revision', r)

    def test_unknown_body_date_is_null_not_mismatch(self):
        p = cl.build_relation(self.C, self.judged())
        self.assertEqual(p['checks'], {'body_original_date': None, 'body_date_matches_receipt': None})
        self.assertEqual(p['warnings'], [])

    def test_body_date_mismatch_only_warns(self):  # DESIGN 3.2-10
        p = cl.build_relation(self.C, self.judged(), body_original_date='2025-12-31')
        self.assertEqual((p['status'], p['corrects_document_id']), ('confirmed', self.O))
        self.assertIs(p['checks']['body_date_matches_receipt'], False)
        self.assertEqual(p['warnings'], ['body_date_mismatch'])

    def test_evidence_must_be_complete(self):
        with self.assertRaises(ValueError):
            cl.build_relation(self.C, self.judged(), evidence=[{'url': 'x'}])


class RelationBookTest(unittest.TestCase):
    A, B, C = '20260103000003', '20260102000002', '20260101000001'

    def test_self_reference_rejected(self):  # 3.2-1
        book = cl.RelationBook()
        with self.assertRaises(cl.RelationError) as e:
            book.add(confirmed(self.A, self.A))
        self.assertEqual(e.exception.code, 'self_reference')
        self.assertEqual(book.relations, {})

    def test_two_cycle_rejected_and_existing_kept(self):  # 3.2-2
        book = cl.RelationBook()
        book.add(confirmed(self.A, self.B))
        before = copy.deepcopy(book.relations)
        with self.assertRaises(cl.RelationError) as e:
            book.add(confirmed(self.B, self.A))
        self.assertEqual(e.exception.code, 'cycle')
        self.assertEqual(book.relations, before)

    def test_three_cycle_rejected_and_existing_kept(self):  # 3.2-2
        book = cl.RelationBook()
        book.add(confirmed(self.A, self.B))
        book.add(confirmed(self.B, self.C))
        before = copy.deepcopy(book.relations)
        with self.assertRaises(cl.RelationError) as e:
            book.add(confirmed(self.C, self.A))
        self.assertEqual(e.exception.code, 'cycle')
        self.assertEqual(book.relations, before)

    def test_original_that_is_a_correction_is_demoted(self):  # 3.2-3
        book = cl.RelationBook()
        book.add(confirmed(self.B, self.C))
        self.assertEqual(book.add(confirmed(self.A, self.B)), 'demoted')
        hold = book.holds[f'{self.A}:corrects']
        self.assertEqual((hold['status'], hold['hold_reason'], hold['candidates'], hold['corrects_document_id']),
                         ('candidate', 'original_is_correction', [self.B], None))
        self.assertNotIn(f'{self.A}:corrects', book.relations)

    def test_original_not_before_correction_rejected(self):  # 3.2-4
        book = cl.RelationBook()
        with self.assertRaises(cl.RelationError) as e:
            book.add(confirmed(self.B, self.A))
        self.assertEqual(e.exception.code, 'order')

    def chain_book(self, case_receipt, order):
        case = next(c for c in load_fixture()['cases'] if c['receipt'] == case_receipt)
        original = case['expected']['corrects_document_id']
        book = cl.RelationBook()
        latest = []
        for receipt in order:
            prior = [r for r in case['expected']['prior_revisions'] if r < receipt]
            book.add(confirmed(receipt, original, prior))
            latest.append(book.latest_correction(original))
        return book, original, latest

    def test_vuno_chain_late_old_revisions_do_not_replace_latest(self):  # 3.2-5
        book, original, latest = self.chain_book('20261111000261', ['20261111000261', '20260929000430', '20261015000277'])
        self.assertEqual(original, '20260828001315')
        self.assertEqual(latest, ['20261111000261'] * 3)
        self.assertEqual(book.corrections_of(original), ['20260929000430', '20261015000277', '20261111000261'])
        self.assertTrue(all(p['corrects_document_id'] == original for p in book.relations.values()))

    def test_three_version_chains(self):  # 3.2-6
        for latest_rcp, middle, original in (('20260116900548', '20250602900183', '20240401901120'),
                                             ('20261130901213', '20261110900420', '20241108900264')):
            book, got, latest = self.chain_book(latest_rcp, [latest_rcp, middle])
            self.assertEqual(got, original)
            self.assertEqual(latest, [latest_rcp, latest_rcp])
            self.assertEqual(book.effective_document(original), latest_rcp)

    def test_same_key_same_content_is_noop_different_is_error(self):  # 3.2-7
        book = cl.RelationBook()
        self.assertEqual(book.add(confirmed(self.A, self.C)), 'added')
        self.assertEqual(book.add(confirmed(self.A, self.C)), 'unchanged')
        with self.assertRaises(cl.RelationError) as e:
            book.add(confirmed(self.A, self.B))
        self.assertEqual(e.exception.code, 'immutable')
        self.assertEqual(book.relations[f'{self.A}:corrects']['corrects_document_id'], self.C)

    def test_hold_does_not_touch_analysis_or_effective_document(self):  # 3.2-8
        analysis = {self.C: {'grade': 'normal', 'input_sha256': 'x'}}
        book = cl.RelationBook(analysis)
        self.assertEqual(book.add(held(self.A, 'candidate', 'reverse_mismatch', [self.C])), 'held')
        self.assertEqual(book.analyses, analysis)
        self.assertEqual(book.effective_document(self.C), self.C)
        self.assertIsNone(book.latest_correction(self.C))
        self.assertEqual(book.relations, {})

    def test_hold_then_confirmed_is_promoted_and_later_hold_keeps_confirmed(self):
        book = cl.RelationBook()
        book.add(held(self.A))
        self.assertEqual(book.add(confirmed(self.A, self.C)), 'promoted')
        self.assertEqual(book.holds, {})
        self.assertEqual(book.add(held(self.A)), 'kept_confirmed')
        self.assertEqual(book.effective_document(self.C), self.A)


class FixtureTest(unittest.TestCase):
    def test_eleven_cases_match_result_table(self):
        cases = load_fixture()['cases']
        self.assertEqual([c['receipt'] for c in cases], list(RESULT_TABLE))
        for case in cases:
            with self.subTest(case=case['company']):
                j = cl.judge(case['receipt'], cl.parse_family(family_html(case['correction_family'])),
                             cl.parse_family(family_html(case['original_family'])))
                self.assertEqual((j['status'], j['original'], j['prior_revisions']),
                                 ('confirmed', *RESULT_TABLE[case['receipt']]))

    def test_fixture_payloads_rebuild_exactly(self):
        for case in load_fixture()['cases']:
            with self.subTest(case=case['company']):
                exp = case['expected']
                j = cl.judge(case['receipt'], cl.parse_family(family_html(case['correction_family'])),
                             cl.parse_family(family_html(case['original_family'])))
                got = cl.build_relation(case['receipt'], j, reason_text=exp['reason_text'], evidence=exp['evidence'],
                                        body_original_date=exp['checks']['body_original_date'])
                self.assertEqual(got, exp)
                self.assertTrue(all(e['read_at_utc'].endswith('Z') for e in exp['evidence']))

    def test_fixture_relations_load_into_one_book(self):
        book = cl.RelationBook()
        for case in load_fixture()['cases']:
            self.assertEqual(book.add(case['expected']), 'added')
        self.assertEqual(len(book.relations), 11)
        self.assertEqual(book.holds, {})


if __name__ == '__main__':
    unittest.main()
