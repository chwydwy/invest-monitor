"""DART-011B viewer and daily-list parsing on synthetic pages (no network)."""
import unittest
from unittest.mock import patch

from . import viewer_text as vt

R = '20261204000597'
MAIN_TOC = f'''<script>
var node1 = {{}};
node1['text'] = "주요사항보고서 / 거래소 신고의무 사항";
node1['rcpNo'] = "{R}"; node1['dcmNo'] = "1"; node1['eleId'] = "0"; node1['offset'] = "0"; node1['length'] = "0";
node1['dtd'] = "dart4.xsd";
var node2 = {{}};
node2['text'] = "타법인 주식 및 출자증권 취득결정";
node2['rcpNo'] = "{R}"; node2['dcmNo'] = "1"; node2['eleId'] = "1"; node2['offset'] = "10"; node2['length'] = "20";
node2['dtd'] = "dart4.xsd";
</script>'''
MAIN_ONE = f'<script>viewDoc("{R}", "9", "0", "0", "0", "dart3.xsd", "");</script>'
COVER = '<p>주요사항보고서 / 거래소 신고의무 사항</p><p>회사명 샘플</p>'
PART = ('<p>타법인 주식 및 출자증권 취득결정</p><table><tr><td>취득금액(원)</td><td>150,000,000,000</td></tr>'
        '<tr><td>생년월일</td><td>19700101</td></tr><tr><td>담당자</td><td>홍길동 (전 화) 02-000-0000</td></tr>'
        '<tr><td>비고</td><td><table><tr><td>내부</td><td>표</td></tr></table></td></tr></table>'
        '<script>var x = 1;</script>')


def list_page(page, pages, total, receipts):
    rows = ''.join(f'<tr><td class="cen_txt">10:{i:02d}</td><td><span class="tag tag_yu">유</span>'
                   f'<a href="#">샘플{i}</a></td><td><a href="/dsaf001/main.do?rcpNo={r}">주요사항보고서&amp;정정</a>'
                   f'</td><td>샘플{i}</td><td>2026.12.04</td><td></td></tr>' for i, r in enumerate(receipts))
    return (f'<input type="hidden" id="totalCnt" value="{total}"><table><tbody>{rows}</tbody></table>'
            f'<div class="pageInfo">[{page}/{pages}] [총 {total}건]</div>').encode('utf-8')


class ViewerTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))

    def test_parts_from_toc_or_single_view(self):
        parts = vt.document_parts(MAIN_TOC, R)
        self.assertEqual([t for t, _ in parts], ['주요사항보고서 / 거래소 신고의무 사항', '타법인 주식 및 출자증권 취득결정'])
        self.assertTrue(parts[1][1].startswith('https://dart.fss.or.kr/report/viewer.do?rcpNo=' + R))
        self.assertEqual(len(vt.document_parts(MAIN_ONE, R)), 1)
        self.assertEqual(vt.document_parts('<html></html>', R), [])

    def test_text_rows_nested_tables_and_scripts(self):
        lines = vt.text_lines(PART)
        self.assertIn('취득금액(원) | 150,000,000,000', lines)
        self.assertIn('비고 | 내부 표', lines)
        self.assertFalse(any('var x' in line for line in lines))

    def test_read_document_drops_cover_contact_and_birth_date(self):
        pages = {vt.main_url(R): MAIN_TOC}
        for _, url in vt.document_parts(MAIN_TOC, R):
            pages[url] = COVER if 'eleId=0' in url else PART
        gets = []

        def get(url):
            gets.append(url)
            return 200, pages[url].encode('utf-8'), 'utf-8'
        doc = vt.read_document(R, get)
        self.assertEqual(len(gets), 3)
        self.assertTrue(doc['input'].startswith('[타법인 주식 및 출자증권 취득결정]'))
        self.assertIn('생년월일 | [제외]', doc['input'])
        self.assertNotIn('홍길동', doc['input'])
        self.assertNotIn('회사명 샘플', doc['input'])
        self.assertEqual({o['reason'] for o in doc['omitted']}, {'contact', 'birthdate_redacted'})
        self.assertEqual(len(doc['sources']), 2)
        self.assertEqual(len(doc['family_evidence']['html_sha256']), 64)
        self.assertNotIn('html', doc)

    @staticmethod
    def long_document(parts=12, lines=120):
        """A cover plus `parts` parts of about 6,000 characters each, with a long clause and a contact line."""
        nodes = [('주요사항보고서 / 거래소 신고의무 사항', COVER)]
        for k in range(1, parts + 1):
            body = [f'<p>{k}. 구역 제목</p>']
            body += [f'<p>{k}-{n} 문장 {"가나다라" * 10} 금액 {k * 1000 + n:,}원</p>' for n in range(lines)]
            body += [f'<p>{"긴조항" * 400}</p>', '<p>담당자 (전 화) 02-000-0000</p>']
            nodes.append((f'{k}. 구역 제목', ''.join(body)))
        script = ''.join(
            f'var node{i} = {{}}; node{i}[\'text\'] = "{t}"; node{i}[\'rcpNo\'] = "{R}"; node{i}[\'dcmNo\'] = "1";'
            f' node{i}[\'eleId\'] = "{i}"; node{i}[\'offset\'] = "{i}"; node{i}[\'length\'] = "1";'
            f' node{i}[\'dtd\'] = "dart4.xsd";\n' for i, (t, _) in enumerate(nodes))
        pages = {vt.main_url(R): f'<script>{script}</script>'}
        for (_, url), (_, html) in zip(vt.document_parts(pages[vt.main_url(R)], R), nodes):
            pages[url] = html
        return pages

    def test_front_part_read_alone_cuts_to_the_same_text_as_the_whole_document(self):
        from .parallel import cut_input
        pages = self.long_document()
        for limit in (30_000, 20_000, 7_000, 1_000):
            whole_gets, part_gets = [], []
            whole = vt.read_document(R, lambda u: (whole_gets.append(u), (200, pages[u].encode(), 'utf-8'))[1])
            front = vt.read_document(R, lambda u: (part_gets.append(u), (200, pages[u].encode(), 'utf-8'))[1],
                                     stop_after=limit)
            self.assertTrue(whole['complete'])
            self.assertFalse(front['complete'])
            self.assertLess(len(part_gets), len(whole_gets))
            self.assertTrue(whole['input'].startswith(front['input'][:limit + 1]))
            self.assertEqual(cut_input(front['input'], limit), cut_input(whole['input'], limit))
            self.assertGreater(len(front['input']), limit)
            self.assertEqual((front['parts_total'], whole['parts_read']), (13, 13))
        # A body shorter than the limit is read whole and comes out the same as before.
        short = vt.read_document(R, lambda u: (200, pages[u].encode(), 'utf-8'), stop_after=400_000)
        self.assertTrue(short['complete'])
        self.assertEqual(short['input'], vt.read_document(R, lambda u: (200, pages[u].encode(), 'utf-8'))['input'])

    def test_a_document_needing_more_than_its_request_limit_is_too_large(self):
        pages = self.long_document()
        gets = []

        def get(url):
            gets.append(url)
            return 200, pages[url].encode(), 'utf-8'
        with self.assertRaises(vt.ReadError) as raised:
            vt.read_document(R, get, stop_after=400_000, max_gets=5)
        self.assertEqual((raised.exception.reason, len(gets)), ('body_too_large', 5))
        gets.clear()
        doc = vt.read_document(R, get, stop_after=7_000, max_gets=5)   # the front part fits within the limit
        self.assertFalse(doc['complete'])
        self.assertLessEqual(len(gets), 5)

    def test_errors(self):
        with self.assertRaises(vt.ReadError) as raised:
            vt.read_document(R, lambda url: (404, b'', None))
        self.assertEqual(raised.exception.reason, 'http_404')
        with self.assertRaises(vt.ReadError) as raised:
            vt.read_document(R, lambda url: (200, '자동입력 방지 문자'.encode(), 'utf-8'))
        self.assertEqual(raised.exception.reason, 'blocked_page')
        with self.assertRaises(vt.ReadError) as raised:
            vt.read_document(R, lambda url: (200, b'<html></html>', 'utf-8'))
        self.assertEqual(raised.exception.reason, 'no_document_node')
        with self.assertRaises(ValueError):
            vt.main_url('123')


class DailyListTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))

    def test_parse_rows(self):
        current, pages, total, rows = vt.parse_daily_list(list_page(1, 1, 2, ['20261204000001', '20261204000002'])
                                                          .decode('utf-8'))
        self.assertEqual((current, pages, total), (1, 1, 2))
        self.assertEqual(rows[0], {'receipt': '20261204000001', 'time': '10:00', 'market': '유', 'company': '샘플0',
                                   'title': '주요사항보고서&정정', 'filer': '샘플0', 'date': '2026.12.04'})

    def test_all_pages_first_by_get_then_by_post(self):
        requests = []

        def get(url):
            requests.append(('GET', url, None))
            return 200, list_page(1, 3, 5, ['20261204000001', '20261204000002']), 'utf-8'

        def post(url, form):
            requests.append(('POST', url, form))
            n = int(form['currentPage'])
            receipts = ['20261204000003', '20261204000004'] if n == 2 else ['20261204000005', '20261204000004']
            return 200, list_page(n, 3, 5, receipts), 'utf-8'
        out = vt.read_daily_list('2026-12-04', get, post)
        self.assertEqual((out['total'], out['pages'], out['requests']), (5, 3, 3))
        self.assertEqual(len(out['rows']), 5)
        self.assertEqual(requests[0][1], 'https://dart.fss.or.kr/dsac001/mainAll.do?selectDate=2026.12.04')
        self.assertEqual([r[2]['currentPage'] for r in requests[1:]], ['2', '3'])
        self.assertTrue(all(r[2]['selectDate'] == '2026.12.04' for r in requests[1:]))

    def test_list_errors(self):
        with self.assertRaises(vt.ReadError):
            vt.read_daily_list('2026-12-04', lambda url: (503, b'', None), None)
        with self.assertRaises(ValueError):
            vt.list_requests('20261204')


if __name__ == '__main__':
    unittest.main()
