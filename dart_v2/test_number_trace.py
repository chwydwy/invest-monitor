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
        self.assertEqual(result['counts'], {'supported': 6, 'supported_converted': 0, 'unit_unconfirmed': 0,
                                            'unsupported_number': 0, 'unknown_as_zero': 0})
        self.assertEqual(result['verified'][:2], [
            {'value': '5546200000000', 'unit': '원', 'kind': 'number'},
            {'value': '17.85', 'unit': '%', 'kind': 'number'}])
        self.assertIn({'value': '2026-12-04', 'unit': None, 'kind': 'date'}, result['verified'])

    def test_converted_or_invented_numbers_are_unsupported_without_arithmetic(self):
        result = trace('계약금액 5.55조 원, 매출 대비 18%, 기간 2027-01-01, 금액 5,546,200,000,000억원', SOURCE)
        statuses = [(i['text'], i['status']) for i in result['items']]
        self.assertEqual(statuses, [('5.55조 원', 'unsupported_number'), ('18%', 'unsupported_number'),
                                    ('2027-01-01', 'unsupported_number'),
                                    ('5,546,200,000,000억원', 'unsupported_number')])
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


    def test_exact_scaled_won_amounts_are_supported_converted(self):
        result = trace('계약금액 5조 5,462억원, 다른 표기 5조5462억 원과 55,462억원', SOURCE)
        self.assertEqual([(i['text'], i['value'], i['status']) for i in result['items']], [
            ('5조 5,462억원', '5546200000000', 'supported_converted'),
            ('5조5462억 원', '5546200000000', 'supported_converted'),
            ('55,462억원', '5546200000000', 'supported_converted')])
        self.assertEqual(result['verified'], [{'value': '5546200000000', 'unit': '원', 'kind': 'number'}])
        literal = trace('각각 6,000억 원 규모 출자', '양사는 각각 6,000억 원 규모의 출자를 진행할 예정')
        self.assertEqual([(i['text'], i['status']) for i in literal['items']], [('6,000억 원', 'supported')])
        self.assertEqual(literal['verified'], [{'value': '600000000000', 'unit': '원', 'kind': 'number'}])
        source = '자금조달 목적 | 시설자금 (원) | 29,300,000,000'
        self.assertEqual(trace('293억 원, 2억 9,300만원', source)['counts']['supported_converted'], 1)

    def test_rounded_or_summed_amounts_stay_unsupported(self):
        source = '시설자금 (원) | 12,500,000,000\n운영자금 (원) | 37,499,918,909'
        result = trace('총 50,000,000,000원(500억 원), 시설자금 125억원, 운영자금 약 375억 원', source)
        self.assertEqual([(i['text'], i['status']) for i in result['items']], [
            ('50,000,000,000원', 'unsupported_number'), ('500억 원', 'unsupported_number'),
            ('125억원', 'supported_converted'), ('375억 원', 'unsupported_number')])

    def test_zero_written_for_a_dash_cell_is_unknown_as_zero(self):
        source = ('신주의 종류와 수 | 보통주식 (주) | -\n기타주식 (주) | 191,473\n'
                  '부채총계 | - | 매출액 | -\n㈜호텔롯데 | 13,846,833 | 38.14 | 0 | 0.00')
        result = trace('보통주식 0주, 부채총계 0원, 기타주식 191,473주, 변경 후 0주(0.00%)', source)
        self.assertEqual([(i['text'], i['status']) for i in result['items']], [
            ('0주', 'unknown_as_zero'), ('0원', 'unknown_as_zero'), ('191,473주', 'supported'),
            ('0주', 'unit_unconfirmed'), ('0.00%', 'unit_unconfirmed')])
        self.assertNotIn('0', [v['value'] for v in result['verified'] if v['unit'] == '원'])


if __name__ == '__main__':
    unittest.main()
