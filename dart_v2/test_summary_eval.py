import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from . import replay
from .gemini_contract import Response
from .summary_eval import GRADE, PROMPT_VERSION, digest, flash_input, load_cases, prompt_for, save_mock, score


def observe(value, quote, unit=None):
    return {'value': value, 'quote': quote, 'unit': unit}


def mock_reply(content, finish='STOP'):
    return Response(200, {}, {'candidates': [
        {'finishReason': finish, 'content': {'parts': [{'text': content}]}}]})


class SummaryEvaluationTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No network in preparation')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))
        self.cases = {case['receipt']: case for case in load_cases()}
        self.case = self.cases['20261130800288']
        self.output = GRADE.sub('', self.case['v1']['output']).strip()
        self.review = {
            'selected': observe('하안주공9단지 시공사 선정', '시공사로 선정되었으며'),
            'amount': observe('9309', '9,309억원', '억원'),
            'ratio': observe('12.58', '12.58%', '%'),
            'selected_at': observe('2026-11-29', '2026.11.29'),
            'vat': observe('예상 공사비에 부가가치세 제외', 'VAT 제외'),
            'contract': observe('예상치 변경 가능, 본계약 체결 시 확정 내용 재공시',
                                '변동될 수 있으며 향후 본계약 체결시 확정 내용을 재공시할 예정입니다.'),
        }

    def test_fixed_sources_hashes_and_prompt_without_answer_key(self):
        self.assertEqual(len(self.cases), 8)
        self.assertNotIn('잠정실적', ''.join(c['title'] for c in self.cases.values()))
        for case in self.cases.values():
            self.assertTrue(case['source'].endswith(case['receipt']))
            self.assertEqual(digest(case['input']), case['input_sha256'])
            prompt = json.loads(flash_input(case).body)['contents'][0]['parts'][0]['text']
            self.assertTrue(prompt.endswith(case['input']))
            self.assertNotIn(case['avoid'], prompt)
        self.assertEqual(self.case['input_sha256'], self.case['v1']['body_sha256'])
        result = score(self.case, self.case['v1']['output'], self.review, source='historical_v1')
        self.assertEqual((result['status'], result['passed_facts'], result['graded_facts']), ('pass', 6, 6))

    def test_amount_unit_omission_certainty_and_date_are_separate(self):
        for identity, replacement, observation, category in (
            ('amount', ('9,309억원', '9,390억원'), observe('9390', '9,390억원', '억원'), 'number_error'),
            ('amount', ('9,309억원', '9,309만원'), observe('9309', '9,309만원', '만원'), 'unit_error'),
            ('amount', ('9,309억원', '9,309조원'), observe('9309', '9,309조원', '조원'), 'unit_error'),
            ('ratio', ('12.58%', '12.58%p'), observe('12.58', '12.58%p', '%p'), 'unit_error'),
            ('amount', ('9,309억원', '비공개'), None, 'core_omission'),
            ('contract', ('변동될 수 있으며 향후 본계약 체결시 확정 내용을 재공시할 예정입니다.',
                          '확정되었고 본계약도 체결됐습니다.'),
             observe('본계약 체결 완료', '본계약도 체결됐습니다.'), 'certainty_error'),
            ('selected_at', ('2026.11.29', '2026.11.30'), observe('2026-11-30', '선정일자: 2026.11.30'),
             'date_error'),
            ('selected', ('시공사로 선정되었으며', '시공사 입찰에 참가했으며'),
             observe('시공사 입찰 참가', '입찰에 참가했으며'), 'fact_error'),
        ):
            with self.subTest(category=category, identity=identity):
                review = self.review.copy()
                if observation is None:
                    del review[identity]
                else:
                    review[identity] = observation
                result = score(self.case, self.output.replace(*replacement), review)
                self.assertEqual(result['status'], 'fail')
                self.assertEqual(result['issues'], [{'fact': identity, 'category': category}])

    def test_unsupported_amount_fails_and_missing_evidence_is_rejected(self):
        output = self.output + '\n영업이익이 100억 원 증가할 전망입니다.'
        result = score(self.case, output, self.review, ['영업이익이 100억 원 증가할 전망입니다.'])
        self.assertEqual((result['status'], result['issues'][0]['category']), ('fail', 'unsupported_claim'))
        with self.assertRaises(ValueError):
            score(self.case, output, self.review, ['출력에 없는 근거'])

    def test_late_caveat_required_only_if_in_frozen_input(self):
        case = self.cases['20261123000383']
        output = ('케이티스카이라이프가 케이티에이치씨엔을 흡수합병할 계획이다.\n'
                  '- 합병계약일: 2026-11-19 → 2026-11-23\n- 합병기일: 2027-06-30 예정\n'
                  '투자자 유의사항: 인허가가 필요하며 거부나 이행 곤란 조건 부과 시 계약이 해제될 수 있다.')
        quotes = ['흡수합병할 계획', '2026-11-19', '2026-11-23', '2027-06-30', '계약이 해제될 수 있다']
        review = {f['id']: observe(f['expected'], quote) for f, quote in zip(case['facts'], quotes)}
        result = score(case, output, review)
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(result['issues'], [{'fact': 'later_clause', 'category': 'outside_input'}])
        del review['approval']
        clipped = output.replace('인허가가 필요하며 거부나 이행 곤란 조건 부과 시 계약이 해제될 수 있다.',
                                 '원문 발췌에 명시된 유의사항 없음')
        self.assertIn({'fact': 'approval', 'category': 'core_omission'}, score(case, clipped, review)['issues'])

    def test_mock_response_storage_includes_held_failure_and_provenance(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(replay, 'gettempdir', return_value=temp))
        path = replay.test_directory() / 'dart005-mock.sqlite3'
        self.assertEqual(save_mock(path, 'ok', self.case, mock_reply(self.output), self.review)['status'], 'pass')
        self.assertEqual(save_mock(path, 'truncated', self.case, mock_reply(self.output, 'MAX_TOKENS'), {})
                         ['issues'], [{'category': 'truncated_answer'}])
        omitted = self.review.copy()
        del omitted['amount']
        self.assertEqual(save_mock(path, 'missing-amount', self.case,
                                  mock_reply(self.output.replace('9,309억원', '비공개')), omitted)['status'], 'fail')
        self.assertEqual(save_mock(path, 'wrong-format', self.case, mock_reply('제목만 있습니다.'), {})
                         ['issues'], [{'category': 'output_format'}])
        with closing(sqlite3.connect(path)) as db:
            rows = db.execute('''SELECT input_hash,prompt_version,prompt_hash,output,assessment,reviewer_evidence
                                 FROM dart005_mock_results ORDER BY rowid''').fetchall()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row[:3] == (self.case['input_sha256'], PROMPT_VERSION, digest(prompt_for(self.case)))
                            for row in rows))
        self.assertIsNone(rows[1][3])
        self.assertEqual([json.loads(row[4])['status'] for row in rows], ['pass', 'held', 'fail', 'held'])
        self.assertEqual(json.loads(rows[0][5])['observations']['amount']['quote'], '9,309억원')
