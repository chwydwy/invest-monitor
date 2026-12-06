import unittest
from datetime import date
from decimal import Decimal

from dart_v2 import correction_diff as cd

FIX = cd.FIXTURE_LAYOUTS  # existing tests read the frozen fixtures, so they name the fixture layouts

EXCHANGE = '''정정신고(보고)
정정일자 | 2026-01-01
3. 정정사유 | 계약금액 변경
4. 정정사항
정정항목 | 정정전 | 정정후
{rows}
-
본문'''


def exchange(*rows):
    return EXCHANGE.format(rows='\n'.join(rows))


class TokensTest(unittest.TestCase):
    def test_units_from_suffix_label_and_item(self):
        self.assertEqual(cd.tokens('1,000원'), [('number', Decimal('1000'), '원')])
        self.assertEqual(cd.tokens('투자금액(원) : 2,000'), [('number', Decimal('2000'), '원')])
        self.assertEqual(cd.tokens('5.5', '비율(%)'), [('number', Decimal('5.5'), '%')])
        self.assertEqual(cd.tokens('3', '금액(원) 비율(%)'), [('number', Decimal('3'), None)])

    def test_dates_and_unknowns(self):
        self.assertEqual(cd.tokens('2026년 11월 9일'), [('date', date(2026, 11, 9))])
        self.assertEqual(cd.tokens('-'), [('unknown',)])
        self.assertEqual(cd.tokens('시작일 (추후 확정)'), [('unknown',)])

    def test_footnote_refs_are_not_numbers(self):
        self.assertEqual(cd.tokens('(주1) 정정 전'), [])


class SummarizeTest(unittest.TestCase):
    def test_single_number(self):
        s = cd.summarize(exchange('2. 계약금액(원) | 100,000 | 150,000'), FIX)
        self.assertEqual((s['layout'], s['reason'], s['changed_rows'], s['number_changes']),
                         ('exchange', '계약금액 변경', 1, 1))
        pair = s['rows'][0]['pairs'][0]
        self.assertEqual((pair['unit'], pair['relative_change']), ('원', Decimal('0.5')))
        self.assertEqual(s['max_abs_relative_change'], Decimal('0.5'))
        self.assertFalse(s['date_only'])

    def test_multiple_items_and_units(self):
        s = cd.summarize(exchange('수량(주) | 1,000 | 900', '비율 | 10% | 12%', '금액 | 200원 | 200원'), FIX)
        self.assertEqual((s['changed_rows'], s['unchanged_rows'], s['number_changes']), (2, 1, 2))
        self.assertEqual([r['pairs'][0]['unit'] for r in s['rows'][:2]], ['주', '%'])
        self.assertEqual(s['rows'][2]['status'], 'unchanged')
        self.assertEqual(cd.tokens('200원'), [('number', Decimal('200'), '원')])
        self.assertEqual(s['max_abs_relative_change'], Decimal('0.2'))

    def test_dates_only(self):
        s = cd.summarize(exchange('납입일 | 2026-03-30 | 2026-02-02'), FIX)
        self.assertTrue(s['date_only'])
        self.assertEqual(s['rows'][0]['pairs'][0]['day_difference'], -56)
        self.assertEqual(s['max_abs_day_difference'], 56)
        self.assertIsNone(s['max_abs_relative_change'])

    def test_dash_is_unknown_not_zero(self):
        s = cd.summarize(exchange('소각예정일 | - | 2026-12-08', '금액(원) | - | 5,000'), FIX)
        pairs = [r['pairs'][0] for r in s['rows']]
        self.assertEqual([p['before'] for p in pairs], [None, None])
        self.assertEqual([p.get('relative_change') for p in pairs], [None, None])
        self.assertEqual(s['unknown_values'], 2)
        self.assertEqual(s['text_changes'], 0)
        self.assertIsNone(s['max_abs_relative_change'])

    def test_no_change(self):
        s = cd.summarize(exchange('금액(원) | 1,000 | 1,000'), FIX)
        self.assertEqual((s['changed_rows'], s['unchanged_rows'], s['date_only']), (0, 1, False))

    def test_text_only_change(self):
        s = cd.summarize(exchange('목적 | 타법인 증권 취득자금 (원): 60 | 기타자금(원): 60'), FIX)
        self.assertEqual((s['changed_rows'], s['number_changes'], s['text_changes']), (1, 0, 1))

    def test_long_text_compared_as_text(self):
        s = cd.summarize(exchange('기타 | ' + '가' * 120 + ' 1 | ' + '가' * 120 + ' 2'), FIX)
        self.assertEqual((s['text_changes'], s['number_changes']), (1, 0))

    def test_unpairable_row_is_unparsed(self):
        s = cd.summarize(exchange('금액 | 1 2 | 3', '이상한 줄'), FIX)
        self.assertEqual((s['changed_rows'], s['unparsed_rows']), (0, 2))

    def test_non_table_input_is_not_zero_change(self):
        s = cd.summarize('단일판매ㆍ공급계약 체결\n계약금액(원) | 1,000', FIX)
        self.assertIsNone(s['layout'])
        for key in ('changed_rows', 'unchanged_rows', 'unparsed_rows', 'number_changes', 'date_only', 'rows'):
            self.assertIsNone(s[key], key)

    def test_report_layout_with_notes_and_carried_reason(self):
        text = '\n'.join(['3. 정정사항', '항 목 | 정정사유 | 정 정 전 | 정 정 후', '※ 안내 문구',
                          '8. 기준일 | 요구에 따른 정정 | 2026년 11월 16일 | (추후 확정)',
                          '19. 결의일 | 2026년 10월 15일 | 2026년 11월 11일', '(주1) 정정 전', '본문'])
        s = cd.summarize(text, FIX)
        self.assertEqual((s['layout'], s['reason'], s['changed_rows'], s['unknown_values']),
                         ('report', '요구에 따른 정정', 2, 1))
        self.assertTrue(s['date_only'])
        self.assertEqual(s['max_abs_day_difference'], 27)

    def test_arrow_layout(self):
        s = cd.summarize('정정사유 | 기재오류\n정정 전/후 투자금액(원) | 100 → 125\n투자대상 | 공장', FIX)
        self.assertEqual((s['layout'], s['reason'], s['rows'][0]['item']), ('arrow', '기재오류', '투자금액(원)'))
        self.assertEqual(s['max_abs_relative_change'], Decimal('0.25'))

    def test_to_record(self):
        r = cd.to_record(cd.summarize(exchange('수량(주) | 3 | 1', '일 | 2026-01-01 | 2026-01-02'), FIX))
        pair = r['rows'][0]['pairs'][0]
        self.assertEqual((pair['before'], pair['relative_change']), ('3', '-0.66666667'))
        self.assertEqual(r['rows'][1]['pairs'][0]['after'], '2026-01-02')


class LayoutOptionTest(unittest.TestCase):
    ARROW = '정정사유 | 기재오류\n정정 전/후 투자금액(원) | 100 → 125'

    def test_default_rejects_arrow_as_parse_failure(self):
        s = cd.summarize(self.ARROW)
        self.assertIsNone(s['layout'])
        self.assertIsNone(s['changed_rows'])
        self.assertEqual(cd.summarize(self.ARROW, cd.FIXTURE_LAYOUTS)['layout'], 'arrow')

    def test_default_reads_operational_layouts(self):
        self.assertEqual(cd.OPERATIONAL_LAYOUTS, ('exchange', 'report'))
        self.assertEqual(cd.summarize(exchange('일 | 2026-01-01 | 2026-01-02'))['layout'], 'exchange')

    def test_unknown_layout_name_is_an_error(self):
        with self.assertRaises(ValueError):
            cd.parse('x', ('exchange', 'csv'))


if __name__ == '__main__':
    unittest.main()
