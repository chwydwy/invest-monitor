import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import replay
from . import summary_trial
from .gemini_budget import Limits
from .gemini_contract import Response, decision_call, flash_call
from .summary_eval import GRADE, flash_input
from .summary_trial import FIRST_RECEIPT, approve_known_stop, attempt, frozen_cases, report, run, save_review
from .test_summary_eval import mock_reply, observe


VALID_OUTPUT = '공개 공시를 요약한 모의 응답입니다.\n\n투자자 유의사항:\n추가 조건을 확인해야 합니다.'


class QualityTrialTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(replay, 'gettempdir', return_value=self.temp))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.path = replay.test_directory() / 'quality-mock.sqlite3'
        self.cases = frozen_cases()
        self.receipt = next(iter(self.cases))
        self.limits = Limits(15, 250_000, 500)
        self.calls = []

    def fake(self, url, body):
        self.calls.append((url, body))
        # Another connection must see the reservation before transport runs.
        self.assertEqual(report(self.path)[-1]['state'], 'reserved')
        return mock_reply(VALID_OUTPUT)

    def seed_legacy_stop(self):
        data = mock_reply(VALID_OUTPUT).data
        data['usageMetadata'] = {'serviceTier': 'priority'}
        self.assertEqual(attempt(self.path, FIRST_RECEIPT, flash_input(self.cases[FIRST_RECEIPT]),
                                 self.limits, lambda *_: Response(200, {}, data)), 'stopped')
        with self.path_db() as db:
            # Simulate the old schema, which did not save the actual tier.
            db.execute('ALTER TABLE dart005_quality DROP COLUMN service_tier')

    def path_db(self):
        return summary_trial.Ledger(self.path).write()

    def test_known_stop_resumes_seven_once_without_rewriting_first(self):
        self.seed_legacy_stop()
        before, = report(self.path)
        with patch.object(summary_trial, 'FIRST_OUTPUT_HASH', summary_trial.digest(before['output'])):
            approve_known_stop(self.path, 1)
            self.assertEqual(run(self.path, self.limits, self.fake), 'all_attempted')
        rows = report(self.path)
        self.assertEqual(len(self.calls), 7)
        self.assertEqual(len(rows), 8)
        self.assertEqual({k: rows[0][k] for k in before}, before)
        self.assertIsNone(rows[0]['service_tier'])
        self.assertEqual(run(self.path, self.limits, self.fake), 'all_attempted')
        self.assertEqual(len(self.calls), 7)

    def test_resume_refuses_wrong_first_response_and_new_stop(self):
        self.seed_legacy_stop()
        with self.assertRaises(ValueError):
            approve_known_stop(self.path, 1)
        with patch.object(summary_trial, 'FIRST_OUTPUT_HASH', summary_trial.digest(VALID_OUTPUT)):
            approve_known_stop(self.path, 1)
            self.assertEqual(run(self.path, self.limits, lambda *_: Response(429, {}, {})), 'stopped')
            approve_known_stop(self.path, 2)
            self.assertEqual(run(self.path, self.limits, self.fake), 'previous_stop_or_uncertain')
        self.assertEqual(len(report(self.path)), 2)
        self.assertEqual(self.calls, [])

    def test_reject_unknown_receipt_wrong_model_and_altered_request(self):
        wrong = decision_call('시험', '고르세요.', {'a': '첫째', 'b': '둘째'})
        for receipt, call in (
            ('00000000000000', flash_input(self.cases[self.receipt])),
            (self.receipt, wrong),
            (self.receipt, flash_call('변경 입력', max_output_tokens=1024)),
        ):
            with self.subTest(receipt=receipt, model=call.model):
                with self.assertRaises(ValueError):
                    attempt(self.path, receipt, call, self.limits, self.fake)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.path.exists())
        with self.assertRaises(ValueError):
            save_review(self.path, self.receipt, {}, ())
        self.assertFalse(self.path.exists())

    def test_eight_reservations_hashes_and_no_replay(self):
        self.assertEqual(run(self.path, self.limits, self.fake), 'all_attempted')
        rows = report(self.path)
        self.assertEqual([row['receipt'] for row in rows], list(self.cases))
        self.assertEqual(len(self.calls), 8)
        for row, (url, body) in zip(rows, self.calls):
            self.assertTrue(url.endswith('gemini-3.5-flash-lite:generateContent'))
            self.assertEqual(row['request_hash'], hashlib.sha256(body).hexdigest())
            self.assertEqual((row['state'], row['http_status'], row['finish_reason']),
                             ('needs_review', 200, 'STOP'))
            self.assertEqual(row['output'], VALID_OUTPUT)
            self.assertIsNotNone(row['elapsed_ms'])
        self.assertEqual(run(Path(self.path), self.limits, self.fake), 'all_attempted')
        self.assertEqual(len(self.calls), 8)

    def test_crash_after_reservation_refuses_replay(self):
        def crash(url, body):
            self.calls.append((url, body))
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            run(self.path, self.limits, crash)
        self.assertEqual(run(Path(self.path), self.limits, self.fake), 'previous_stop_or_uncertain')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([(r['receipt'], r['state']) for r in report(self.path)],
                         [(self.receipt, 'reserved')])

    def test_network_and_truncation_hold_but_429_persists_global_stop(self):
        replies = iter((TimeoutError(), mock_reply('응답 일부', 'MAX_TOKENS'), Response(429, {}, {})))

        def failures(url, body):
            self.calls.append((url, body))
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply
        self.assertEqual(run(self.path, self.limits, failures), 'stopped')
        rows = report(self.path)
        self.assertEqual([r['reason'] for r in rows],
                         ['timeout', 'truncated_answer', 'provider_rate_limit'])
        self.assertEqual([r['state'] for r in rows], ['held', 'held', 'stopped'])
        self.assertEqual(rows[1]['output'], '응답 일부')
        self.assertEqual(run(Path(self.path), self.limits, self.fake), 'previous_stop_or_uncertain')
        self.assertEqual(len(self.calls), 3)

    def test_provider_auth_and_billing_stop_at_first_attempt(self):
        for status, payload, expected in (
            (403, {}, 'permission'),
            (402, {}, 'request_or_configuration'),
            (200, {'usageMetadata': {'serviceTier': 'PRIORITY'}}, 'unexpected_service_tier'),
        ):
            with self.subTest(status=status):
                path = self.path.with_name(f'quality-{status}.sqlite3')
                def first(url, body):
                    self.calls.append(url)
                    return Response(status, {}, payload)
                self.assertEqual(run(path, self.limits, first), 'stopped')
                self.assertEqual([row['reason'] for row in report(path)], [expected])
        self.assertEqual(len(self.calls), 3)

    def test_documented_service_tiers_are_recognized_and_recorded(self):
        for index, (raw, expected, state) in enumerate((
            ('standard', 'standard', 'needs_review'),
            ('unspecified', 'unspecified', 'needs_review'),
            ('STANDARD', 'standard', 'needs_review'),
            ('flex', 'flex', 'stopped'),
            ('priority', 'priority', 'stopped'),
            ('unexpected-value', 'unknown', 'stopped'),
        )):
            with self.subTest(tier=raw):
                path = self.path.with_name(f'quality-tier-{index}.sqlite3')
                reply = mock_reply(VALID_OUTPUT)
                reply.data['usageMetadata'] = {'serviceTier': raw}
                actual = attempt(path, self.receipt, flash_input(self.cases[self.receipt]),
                                 self.limits, lambda *_: reply)
                self.assertEqual(actual, state)
                self.assertEqual(report(path)[0]['service_tier'], expected)

    def test_held_format_saves_output_and_review_is_immutable(self):
        self.assertEqual(attempt(self.path, self.receipt, flash_input(self.cases[self.receipt]),
                                 self.limits, lambda *_: mock_reply('유의사항 제목이 없는 응답')), 'held')
        self.assertEqual(report(self.path)[0]['reason'], 'output_format')
        receipt = '20261130800288'
        case = self.cases[receipt]
        output = GRADE.sub('', case['v1']['output']).strip()
        response = mock_reply(output)
        response.data['usageMetadata'] = {'promptTokenCount': 101, 'candidatesTokenCount': 23}
        result = attempt(self.path, receipt, flash_input(case), self.limits, lambda *_: response)
        self.assertEqual(result, 'needs_review')
        review = {'amount': observe('9309', '9,309억원', '억원')}
        result = save_review(self.path, receipt, review, ())
        self.assertEqual((result['status'], result['passed_facts']), ('fail', 1))
        with self.assertRaises(ValueError):
            save_review(self.path, receipt, {}, ())
        stored = report(self.path)[-1]
        self.assertEqual(stored['state'], 'fail')
        self.assertEqual(stored['actual_input'], 101)
        self.assertIn('9,309억원', stored['review'])

    def test_windows_cli_hidden_key_is_only_process_local(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import os
        args = ['summary_trial', 'run', '--verified-free-unlinked',
                '--limits', '15', '250000', '500', '--prompt-key']
        printed = StringIO()
        entry = self.enterContext(patch('dart_v2.summary_trial.fixed_path', return_value=self.path))
        prompt = self.enterContext(patch('dart_v2.summary_trial.getpass.getpass', return_value='mock.key'))
        self.enterContext(patch('dart_v2.summary_trial.sys.stdin.isatty', return_value=True))
        self.enterContext(patch('dart_v2.summary_trial.sys.argv', args))
        self.enterContext(patch.dict(os.environ, {summary_trial.KEY_ENV: ''}))
        def fake_post(_url, _body, key):
            self.assertEqual(os.environ[summary_trial.KEY_ENV], key)
            return Response(403, {}, {})
        self.enterContext(patch('dart_v2.summary_trial._post', side_effect=fake_post))
        with redirect_stdout(printed):
            self.assertEqual(summary_trial.main(), 2)
        entry.assert_called_once()
        prompt.assert_called_once()
        self.assertNotIn(summary_trial.KEY_ENV, os.environ)
        self.assertNotIn('mock.key', printed.getvalue())
        self.assertNotIn(b'mock.key', self.path.read_bytes())
