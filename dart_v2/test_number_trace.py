import unittest

from .number_trace import extract, trace


SOURCE = '''계약금액(원) | 5,546,200,000,000
매출액대비(%) | 17.85
계약일자 | 2026-12-04
신주배정기준일 | 2026년 11월 16일
소각할 주식의 수(주) | 1,982,703
매매거래정지 | 2026-10-21 15:53:00 ~ 장종료시까지'''


class NumberTraceTest(unittest.TestCase):
    def test_literal_numbers_dates_and_units_are_supported(self):
        summary = ('계약금액은 5,546,200,000,000원으로 매출액 대비 17.85%이다. 계약일은 2026년 12월 4일이고 '
                   '배정기준일은 2026-11-16, 소각 주식은 1,982,703주다. 15:53부터 정지된다.')
        result = trace(summary, SOURCE)
        self.assertEqual(result['counts'], {'supported': 6, 'unit_unconfirmed': 0, 'unsupported_number': 0})
        self.assertEqual(result['verified'][:2], [
            {'value': '5546200000000', 'unit': '원', 'kind': 'number'},
            {'value': '17.85', 'unit': '%', 'kind': 'number'}])
        self.assertIn({'value': '2026-12-04', 'unit': None, 'kind': 'date'}, result['verified'])

    def test_converted_or_invented_numbers_are_unsupported_without_arithmetic(self):
        result = trace('계약금액 5.55조 원, 매출 대비 18%, 기간 2027-01-01, 금액 5,546,200,000,000억원', SOURCE)
        statuses = [(i['text'], i['status']) for i in result['items']]
        self.assertEqual(statuses, [('5.55조 원', 'unsupported_number'), ('18%', 'unsupported_number'),
                                    ('2027-01-01', 'unsupported_number'),
                                    ('5,546,200,000,000억원', 'unit_unconfirmed')])
        self.assertEqual(result['verified'], [])

    def test_list_markers_are_ignored_and_partial_digits_do_not_match(self):
        items = extract('1. 항목\n- 2 건이 아니라 7. 계약일자, 코드 12345')
        self.assertEqual([(i['value'], i['unit']) for i in items], [('2', '건'), ('12345', None)])
        self.assertEqual(trace('금액 546,200원', SOURCE)['items'][0]['status'], 'unsupported_number')
        self.assertEqual(trace('비율 7.85%', SOURCE)['items'][0]['status'], 'unsupported_number')

    def test_two_digit_year_dates_match_only_as_written(self):
        source = "소송 진행 경과 - '26.10.30. : 항소심 사건 접수"
        result = trace("- '26.10.30.: 항소심 접수, '26.11.02.: 보정명령, 2026-10-30 접수", source)
        self.assertEqual([(i['value'], i['status']) for i in result['items']],
                         [("'26.10.30", 'supported'), ("'26.11.02", 'unsupported_number'),
                          ('2026-10-30', 'unsupported_number')])


if __name__ == '__main__':
    unittest.main()
