import dataclasses
import hashlib
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import candidate_summary as cs
from . import replay
from .gemini_budget import Limits
from .gemini_contract import Response, flash_call
from .importance_eval import load_expected
from .summary_eval import flash_input
from .test_summary_eval import mock_reply


VALID = '공시 입력을 요약한 모의 응답이다.\n- 계약금액: 5,546,200,000,000원\n\n투자자 유의사항:\n변동될 수 있음.'


def reply(text=VALID, tier='standard', finish='STOP'):
    response = mock_reply(text, finish)
    response.data['usageMetadata'] = {'promptTokenCount': 500, 'candidatesTokenCount': 200,
                                      'totalTokenCount': 700, 'serviceTier': tier}
    return response


class Clock:
    def __init__(self):
        self.now = 1_796_500_000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class CandidateSummaryTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(replay, 'gettempdir', return_value=self.temp))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))
        self.path = replay.test_directory() / cs.DB_NAME
        self.cases = cs.frozen_cases()
        self.limits = Limits(15, 250_000, 500)
        self.clock = Clock()
        self.calls = []

    def go(self, transport):
        run_id = cs.start_run(self.path, 'claude-code', 'mock', self.limits, self.clock())
        return cs.run(self.path, run_id, self.limits, transport, clock=self.clock, sleep=self.clock.sleep)

    def fake(self, replies=None):
        def transport(url, body):
            self.calls.append((url, body, self.clock()))
            self.assertEqual(cs.report(self.path)['rows'][-1]['state'], 'reserved')
            item = next(replies) if replies else reply()
            if isinstance(item, Exception):
                raise item
            return item
        return transport

    def test_frozen_order_requests_and_no_grade_in_request(self):
        self.assertEqual(len(self.cases), 22)
        self.assertEqual(list(self.cases)[0], '20261204800252')
        self.assertEqual(list(self.cases)[-1], '20261203800636')
        grades = {'critical', 'normal', 'exclude', '확정', 'expected'}
        for receipt, case in self.cases.items():
            body = flash_input(case).body.decode('utf-8')
            self.assertIn(json.dumps(case['input'], ensure_ascii=False)[1:40], body)
            for marker in grades | {load_expected()[receipt]}:
                self.assertNotIn(f'"{marker}"', body)
            self.assertIn('"maxOutputTokens":1024', body)
        self.assertLess(max(p['estimated_input'] for p in cs.plan()), self.limits.tpm)

    def test_twenty_two_calls_once_each_spaced_and_recorded(self):
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        data = cs.report(self.path)
        rows = data['rows']
        self.assertEqual(len(self.calls), 22)
        self.assertEqual([r['receipt'] for r in rows], list(self.cases))
        self.assertEqual([r['seq'] for r in rows], list(range(1, 23)))
        for row, (url, body, at) in zip(rows, self.calls):
            self.assertTrue(url.endswith('gemini-3.5-flash-lite:generateContent'))
            self.assertEqual(row['request_hash'], hashlib.sha256(body).hexdigest())
            self.assertEqual((row['state'], row['service_tier'], row['actual_input']), ('summarized', 'standard', 500))
        gaps = [b[2] - a[2] for a, b in zip(self.calls, self.calls[1:])]
        self.assertGreaterEqual(min(gaps), cs.MIN_INTERVAL)
        run, = data['runs']
        self.assertEqual((run['operator'], run['key_source'], run['attempt_cap'], run['model']),
                         ('claude-code', 'mock', 22, 'gemini-3.5-flash-lite'))
        self.assertEqual(run['inputs_sha256'], cs.inputs_file_hash())
        # A second run never calls again.
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        self.assertEqual(len(self.calls), 22)

    def test_interval_is_enforced_by_the_ledger(self):
        run_id = cs.start_run(self.path, 'user', 'mock', self.limits, self.clock())
        first, second = list(self.cases.items())[:2]
        self.assertEqual(cs.attempt(self.path, run_id, 1, first[0], flash_input(first[1]), self.limits,
                                    self.fake(), clock=self.clock), 'summarized')
        self.clock.now += 10
        self.assertEqual(cs.attempt(self.path, run_id, 2, second[0], flash_input(second[1]), self.limits,
                                    self.fake(), clock=self.clock), 'interval')
        self.assertEqual(len(self.calls), 1)

    def test_stop_conditions_stop_at_once_and_block_later_runs(self):
        for name, item, reason in (
            ('401', Response(401, {}, {}), 'authentication'),
            ('403', Response(403, {}, {}), 'permission'),
            ('429', Response(429, {}, {}), 'provider_rate_limit'),
            ('flex', reply(tier='flex'), 'unexpected_service_tier'),
            ('missing-tier', mock_reply(VALID), 'unexpected_service_tier'),
            ('timeout', TimeoutError(), 'timeout'),
            ('network', ConnectionResetError(), 'network_error'),
        ):
            with self.subTest(name):
                self.path = replay.test_directory() / f'b1-{name}.sqlite3'
                self.calls = []
                self.assertEqual(self.go(self.fake(iter([item]))), 'stopped')
                self.assertEqual([(r['state'], r['reason']) for r in cs.report(self.path)['rows']],
                                 [('stopped', reason)])
                self.assertEqual(self.go(self.fake()), 'previous_stop_or_uncertain')
                self.assertEqual(len(self.calls), 1)

    def test_held_is_not_recalled_and_two_in_a_row_stop(self):
        replies = iter([reply('응답 일부', finish='MAX_TOKENS'), reply(), reply('형식 없는 응답'),
                        reply('', finish='STOP')])
        self.assertEqual(self.go(self.fake(replies)), 'consecutive_held')
        rows = cs.report(self.path)['rows']
        self.assertEqual([(r['state'], r['reason']) for r in rows],
                         [('held', 'truncated_answer'), ('summarized', 'shape_valid'),
                          ('held', 'output_format'), ('held', 'missing_text')])
        self.assertEqual(rows[0]['output'], '응답 일부')
        self.assertEqual(self.go(self.fake()), 'consecutive_held')
        self.assertEqual(len(self.calls), 4)

    def test_crash_after_reservation_refuses_replay(self):
        def crash(url, body):
            self.calls.append(url)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.go(crash)
        self.assertEqual(self.go(self.fake()), 'previous_stop_or_uncertain')
        self.assertEqual(len(self.calls), 1)

    def test_altered_request_wrong_receipt_and_dart005_db_are_rejected(self):
        run_id = cs.start_run(self.path, 'user', 'mock', self.limits, self.clock())
        receipt, case = next(iter(self.cases.items()))
        for r, call in (('00000000000000', flash_input(case)),
                        (receipt, flash_call('변경 입력', max_output_tokens=1024))):
            with self.assertRaises(ValueError):
                cs.attempt(self.path, run_id, 1, r, call, self.limits, self.fake(), clock=self.clock)
        for name in cs.FORBIDDEN_DB_NAMES:
            with self.assertRaises(ValueError):
                cs.start_run(self.path.with_name(name), 'user', 'mock', self.limits, self.clock())
            self.assertFalse(self.path.with_name(name).exists())
        with self.assertRaises(ValueError):
            cs.frozen_cases(dataclasses.replace(cs.B1, requests_hash='0' * 64))
        with self.assertRaises(ValueError):
            cs.start_run(self.path, 'someone', 'mock', self.limits, self.clock())
        self.assertEqual(self.calls, [])

    def test_export_has_outputs_traces_and_hashes_with_lf(self):
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        folder = Path(self.temp, 'evidence')
        outputs = cs.export(self.path, folder)
        raw = (folder / 'outputs.json').read_bytes()
        self.assertNotIn(b'\r\n', raw)
        self.assertEqual((folder / 'SHA256SUMS.txt').read_text(encoding='ascii'),
                         f'{hashlib.sha256(raw).hexdigest()}  outputs.json\n')
        first = outputs[0]
        self.assertEqual(first['trace']['counts']['supported'], 1)
        self.assertEqual(first['trace']['verified'], [{'value': '5546200000000', 'unit': '원', 'kind': 'number'}])
        self.assertEqual(outputs[1]['trace']['counts']['unsupported_number'], 1)
        self.assertTrue(first['started_kst'].endswith('+09:00'))

    def test_cli_requires_confirmation_stored_key_and_keeps_key_out_of_output(self):
        entry = self.enterContext(patch('dart_v2.candidate_summary.fixed_path', return_value=self.path))
        for args in (['--stage', 'b1s', 'run', '--limits', '15', '250000', '500', '--stored-key', '--operator', 'user'],
                     ['--stage', 'b1s', 'run', '--verified-free-unlinked', '--limits', '15', '250000', '500',
                      '--operator', 'user'],
                     ['run', '--verified-free-unlinked', '--limits', '15', '250000', '500', '--stored-key',
                      '--operator', 'user']):
            with patch('sys.argv', ['candidate_summary', *args]), self.assertRaises(SystemExit):
                cs.main()
        self.assertFalse(self.path.exists())
        # Since DART-007B1 the real b1s stage is refused too; the key handling is checked on a runnable copy.
        self.assertFalse(cs.B1S.runnable)
        runnable = dataclasses.replace(cs.B1S, runnable=True)
        self.enterContext(patch.dict(cs.SPECS, {'b1s': runnable}))
        key = self.enterContext(patch('dart_v2.candidate_summary.load_key', return_value='mock.key'))
        self.enterContext(patch('dart_v2.candidate_summary.time.sleep'))
        self.enterContext(patch('dart_v2.candidate_summary._post', return_value=Response(403, {}, {})))
        printed = StringIO()
        with patch('sys.argv', ['candidate_summary', '--stage', 'b1s', 'run', '--verified-free-unlinked', '--limits', '15',
                                '250000', '500', '--stored-key', '--operator', 'claude-code']), \
                redirect_stdout(printed):
            self.assertEqual(cs.main(), 2)
        key.assert_called_once()
        self.assertGreaterEqual(entry.call_count, 1)
        self.assertNotIn('mock.key', printed.getvalue())
        self.assertNotIn(b'mock.key', self.path.read_bytes())
        self.assertNotIn(cs.KEY_ENV, os.environ)
        run, = cs.report(self.path)['runs']
        self.assertEqual((run['operator'], run['key_source'], run['stage']), ('claude-code', 'stored-key', 'b1s'))
        entry.assert_called_with(runnable)


class SupplementTest(unittest.TestCase):
    """DART-006B2 #16 supplement: one Flash-Lite call with a 2,048-token output limit, own database."""

    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(replay, 'gettempdir', return_value=self.temp))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.path = replay.test_directory() / cs.B1S.db_name
        self.limits = Limits(15, 250_000, 500)
        self.clock = Clock()
        self.calls = []

    def go(self, item):
        def transport(url, body):
            self.calls.append(body)
            return item
        run_id = cs.start_run(self.path, 'claude-code', 'mock', self.limits, self.clock(), cs.B1S)
        return cs.run(self.path, run_id, self.limits, transport, clock=self.clock, sleep=self.clock.sleep,
                      spec=cs.B1S)

    def test_only_case_16_once_with_2048_limit_and_recorded_difference(self):
        self.assertEqual(list(cs.frozen_cases(cs.B1S)), ['20260326000976'])
        self.assertEqual(cs.B1S.cap, 1)
        self.assertEqual(self.go(reply()), 'all_attempted')
        body = json.loads(self.calls[0])
        self.assertEqual(body['generationConfig']['maxOutputTokens'], 2048)
        self.assertEqual(body['contents'][0]['parts'][0]['text'],
                         json.loads(flash_input(cs.frozen_cases(cs.B1S)['20260326000976']).body)
                         ['contents'][0]['parts'][0]['text'])
        data = cs.report(self.path)
        row, = data['rows']
        self.assertEqual((row['seq'], row['state']), (16, 'summarized'))
        run, = data['runs']
        self.assertEqual((run['stage'], run['max_output_tokens'], run['attempt_cap']), ('b1s', 2048, 1))
        self.assertIn('differs', run['note'])
        self.assertEqual(self.go(reply()), 'all_attempted')
        self.assertEqual(len(self.calls), 1)

    def test_truncated_again_is_held_and_never_recalled(self):
        self.assertEqual(self.go(reply('응답 일부', finish='MAX_TOKENS')), 'all_attempted')
        self.assertEqual([(r['state'], r['reason']) for r in cs.report(self.path)['rows']],
                         [('held', 'truncated_answer')])
        self.assertEqual(self.go(reply()), 'all_attempted')
        self.assertEqual(len(self.calls), 1)

    def test_stop_and_other_receipts_or_b1_requests_are_refused(self):
        self.assertEqual(self.go(Response(429, {}, {})), 'stopped')
        self.assertEqual(self.go(reply()), 'previous_stop_or_uncertain')
        run_id = cs.start_run(self.path, 'user', 'mock', self.limits, self.clock(), cs.B1S)
        case = cs.load_inputs()['20260326000976']
        for receipt, call in (('20261204800252', cs.request(cs.load_inputs()['20261204800252'], cs.B1S)),
                              ('20260326000976', flash_input(case))):
            with self.assertRaises(ValueError):
                cs.attempt(self.path, run_id, 16, receipt, call, self.limits, lambda *_: reply(), spec=cs.B1S)
        self.assertEqual(len(self.calls), 1)


if __name__ == '__main__':
    unittest.main()
