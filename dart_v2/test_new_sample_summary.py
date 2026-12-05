import hashlib
import json
import os
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import new_sample_summary as ns
from . import replay
from .disclosure_type import classify
from .gemini_budget import Limits
from .gemini_contract import Response, flash_call
from .test_candidate_summary import VALID, Clock, reply
from .test_summary_eval import mock_reply


BORDERLINE = {3, 6, 8, 10, 12, 16, 17, 20, 21, 22, 23, 24}
CRITICAL = {3, 11, 16, 21}
EXCLUDE = {13, 15, 20}
NO_RULE = {19, 21, 24}
SUMMARIES_SHA256 = '55ab4c062666771f5634d51aa43a8911f1f04de902e9dd4d3825404321238744'


class FixtureTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.cases = ns.frozen_cases()

    def test_inputs_order_hashes_and_requests_are_frozen(self):
        self.assertEqual(len(self.cases), 24)
        self.assertEqual(list(self.cases)[0], '20260929800185')
        self.assertEqual(list(self.cases)[-1], '20260401801656')
        with self.assertRaises(ValueError):
            ns.frozen_cases('0' * 64)
        expected = ns.load_expected()
        for receipt, case in self.cases.items():
            body = ns.request(case).body.decode('utf-8')
            self.assertIn('"maxOutputTokens":2048', body)
            self.assertIn(json.dumps(case['input'], ensure_ascii=False)[1:40], body)
            for marker in ('critical', 'normal', 'exclude', '확정', 'expected', expected[receipt]['grade']):
                self.assertNotIn(f'"{marker}"', body)
            supplement = ns.request(case, ns.SUPPLEMENT_TOKENS).body.decode('utf-8')
            self.assertEqual(supplement, body.replace('"maxOutputTokens":2048', '"maxOutputTokens":4096'))
        self.assertLess(max(p['estimated_input'] for p in ns.plan()), 250_000)

    def test_expected_grades_match_the_confirmed_table(self):
        expected = ns.load_expected()
        self.assertEqual(list(expected), list(self.cases))
        self.assertEqual(Counter(i['grade'] for i in expected.values()),
                         {'critical': 4, 'normal': 17, 'exclude': 3})
        for seq, item in enumerate(expected.values(), 1):
            grade = 'critical' if seq in CRITICAL else 'exclude' if seq in EXCLUDE else 'normal'
            self.assertEqual((item['seq'], item['grade'], item['borderline']), (seq, grade, seq in BORDERLINE))
            self.assertEqual(item['rule'] == '없음', seq in NO_RULE)
        self.assertEqual([s for s, i in enumerate(expected.values(), 1) if i['rule'] == '정정원칙'], [13, 15, 20, 22])
        self.assertNotIn(b'\r\n', ns.EXPECTED.read_bytes())

    def test_case_types_are_the_classifier_output_and_file_is_current(self):
        types = ns.case_types()
        for receipt, case in self.cases.items():
            self.assertEqual(types[receipt], classify(case['title']))
            self.assertEqual(types[receipt], case['types'])
        before = ns.CASE_TYPES.read_bytes()
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp, 'types.json')
            ns.write_case_types(target)
            self.assertEqual(target.read_bytes(), before)
        self.assertNotIn(b'\r\n', before)

    def test_frozen_summaries_cover_the_24_cases_from_the_live_run(self):
        raw = ns.SUMMARIES.read_bytes()
        self.assertNotIn(b'\r\n', raw)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), SUMMARIES_SHA256)
        summaries = ns.load_summaries()
        self.assertEqual(list(summaries), list(self.cases))
        for receipt, row in summaries.items():
            self.assertEqual((row['state'], row['origin'], row['max_output_tokens']), ('summarized', '007b1', 2048))
            self.assertEqual(row['request_sha256'], hashlib.sha256(ns.request(self.cases[receipt]).body).hexdigest())


class NewSampleSummaryTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(replay, 'gettempdir', return_value=self.temp))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))
        self.path = replay.test_directory() / ns.DB_NAME
        self.cases = ns.frozen_cases()
        self.limits = Limits(15, 250_000, 500)
        self.clock = Clock()
        self.calls = []

    def go(self, transport):
        run_id = ns.start_run(self.path, 'claude-code', 'mock', self.limits, self.clock())
        return ns.run(self.path, run_id, self.limits, transport, clock=self.clock, sleep=self.clock.sleep)

    def fake(self, replies=None):
        def transport(url, body):
            self.calls.append((url, body, self.clock()))
            self.assertEqual(ns.report(self.path)['rows'][-1]['state'], 'reserved')
            item = next(replies, None) if replies else None
            item = item or reply()
            if isinstance(item, Exception):
                raise item
            return item
        return transport

    def test_twenty_four_calls_once_each_spaced_and_recorded(self):
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        data = ns.report(self.path)
        rows = data['rows']
        self.assertEqual(len(self.calls), 24)
        self.assertEqual([r['receipt'] for r in rows], list(self.cases))
        self.assertEqual([r['seq'] for r in rows], list(range(1, 25)))
        self.assertEqual({(r['kind'], r['max_output_tokens']) for r in rows}, {('main', 2048)})
        for row, (url, body, _) in zip(rows, self.calls):
            self.assertTrue(url.endswith('gemini-3.5-flash-lite:generateContent'))
            self.assertEqual(row['request_hash'], hashlib.sha256(body).hexdigest())
            self.assertEqual((row['state'], row['service_tier'], row['actual_input']), ('summarized', 'standard', 500))
        gaps = [b[2] - a[2] for a, b in zip(self.calls, self.calls[1:])]
        self.assertGreaterEqual(min(gaps), ns.MIN_INTERVAL)
        run, = data['runs']
        self.assertEqual((run['operator'], run['key_source'], run['attempt_cap'], run['stage'], run['max_output_tokens'],
                          run['supplement_tokens']), ('claude-code', 'mock', 30, '007b1', 2048, 4096))
        self.assertEqual((run['inputs_sha256'], run['selection_sha256'], run['requests_sha256']),
                         (ns.INPUTS_SHA256, ns.SELECTION_SHA256, ns.REQUESTS_HASH))
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        self.assertEqual(len(self.calls), 24)

    def test_max_tokens_gets_one_supplement_with_4096_and_never_more(self):
        replies = iter([reply('응답 일부', finish='MAX_TOKENS')])
        self.assertEqual(self.go(self.fake(replies)), 'all_attempted')
        self.assertEqual(len(self.calls), 25)
        rows = ns.report(self.path)['rows']
        self.assertEqual((rows[0]['state'], rows[0]['reason'], rows[0]['finish_reason']),
                         ('held', 'truncated_answer', 'MAX_TOKENS'))
        last = rows[-1]
        self.assertEqual((last['attempt'], last['seq'], last['kind'], last['max_output_tokens'], last['state']),
                         (25, 1, 'supplement', 4096, 'summarized'))
        self.assertEqual(json.loads(self.calls[-1][1])['generationConfig']['maxOutputTokens'], 4096)
        final = ns.final_rows(self.path)
        self.assertEqual((final[0]['kind'], len(final)), ('supplement', 24))
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        self.assertEqual(len(self.calls), 25)

    def test_supplement_cut_again_is_held_and_not_recalled(self):
        replies = iter([reply('일부', finish='MAX_TOKENS')] + [None] * 23 + [reply('또 일부', finish='MAX_TOKENS')])
        self.assertEqual(self.go(self.fake(replies)), 'all_attempted')
        self.assertEqual(ns.report(self.path)['rows'][-1]['state'], 'held')
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        self.assertEqual(len(self.calls), 25)

    def test_other_held_reasons_get_no_supplement_and_two_in_a_row_stop(self):
        replies = iter([reply('형식 없는 응답'), reply(), reply('', finish='STOP'), reply('형식 없는 응답')])
        self.assertEqual(self.go(self.fake(replies)), 'consecutive_held')
        rows = ns.report(self.path)['rows']
        self.assertEqual([(r['state'], r['reason']) for r in rows],
                         [('held', 'output_format'), ('summarized', 'shape_valid'), ('held', 'missing_text'),
                          ('held', 'output_format')])
        run_id = ns.start_run(self.path, 'user', 'mock', self.limits, self.clock())
        receipt, case = next(iter(self.cases.items()))
        self.assertEqual(ns.attempt(self.path, run_id, receipt, 'supplement', ns.request(case, 4096), self.limits,
                                    self.fake(), clock=self.clock), 'consecutive_held')
        self.assertEqual(len(self.calls), 4)

    def test_supplement_is_refused_unless_the_main_call_was_cut_by_max_tokens(self):
        run_id = ns.start_run(self.path, 'user', 'mock', self.limits, self.clock())
        receipt, case = next(iter(self.cases.items()))
        self.assertEqual(ns.attempt(self.path, run_id, receipt, 'supplement', ns.request(case, 4096), self.limits,
                                    self.fake(), clock=self.clock), 'not_truncated')
        self.assertEqual(ns.attempt(self.path, run_id, receipt, 'main', ns.request(case), self.limits,
                                    self.fake(), clock=self.clock), 'summarized')
        self.clock.now += 20
        self.assertEqual(ns.attempt(self.path, run_id, receipt, 'supplement', ns.request(case, 4096), self.limits,
                                    self.fake(), clock=self.clock), 'not_truncated')
        self.assertEqual(len(self.calls), 1)

    def test_cap_of_thirty_and_interval_are_enforced_by_the_ledger(self):
        run_id = ns.start_run(self.path, 'user', 'mock', self.limits, self.clock())
        (r1, c1), (r2, c2), (r3, c3) = list(self.cases.items())[:3]
        self.assertEqual(ns.attempt(self.path, run_id, r1, 'main', ns.request(c1), self.limits, self.fake(),
                                    clock=self.clock), 'summarized')
        self.clock.now += 10
        self.assertEqual(ns.attempt(self.path, run_id, r2, 'main', ns.request(c2), self.limits, self.fake(),
                                    clock=self.clock), 'interval')
        self.clock.now += 10
        with patch.object(ns, 'CAP', 2):
            self.assertEqual(ns.attempt(self.path, run_id, r2, 'main', ns.request(c2), self.limits, self.fake(),
                                        clock=self.clock), 'summarized')
            self.clock.now += 20
            self.assertEqual(ns.attempt(self.path, run_id, r3, 'main', ns.request(c3), self.limits, self.fake(),
                                        clock=self.clock), 'trial_cap')
        self.assertEqual(len(self.calls), 2)

    def test_stop_conditions_stop_at_once_and_block_later_runs(self):
        for name, item, reason in (
            ('401', Response(401, {}, {}), 'authentication'),
            ('403', Response(403, {}, {}), 'permission'),
            ('429', Response(429, {}, {}), 'provider_rate_limit'),
            ('500', Response(500, {}, {}), 'provider_transient'),
            ('flex', reply(tier='flex'), 'unexpected_service_tier'),
            ('missing-tier', mock_reply(VALID), 'unexpected_service_tier'),
            ('timeout', TimeoutError(), 'timeout'),
            ('network', ConnectionResetError(), 'network_error'),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as temp, \
                    patch.object(replay, 'gettempdir', return_value=temp):
                self.path = replay.test_directory() / ns.DB_NAME
                self.calls = []
                self.assertEqual(self.go(self.fake(iter([item]))), 'stopped')
                self.assertEqual([(r['state'], r['reason']) for r in ns.report(self.path)['rows']],
                                 [('stopped', reason)])
                self.assertEqual(self.go(self.fake()), 'previous_stop_or_uncertain')
                self.assertEqual(len(self.calls), 1)

    def test_crash_after_reservation_refuses_replay(self):
        def crash(url, body):
            self.calls.append(url)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.go(crash)
        self.assertEqual(self.go(self.fake()), 'previous_stop_or_uncertain')
        self.assertEqual(len(self.calls), 1)

    def test_altered_requests_and_earlier_databases_are_rejected(self):
        run_id = ns.start_run(self.path, 'user', 'mock', self.limits, self.clock())
        receipt, case = next(iter(self.cases.items()))
        for r, kind, call in (('00000000000000', 'main', ns.request(case)),
                              (receipt, 'main', flash_call('변경 입력', max_output_tokens=2048)),
                              (receipt, 'main', ns.request(case, 1024)),
                              (receipt, 'main', ns.request(case, 4096)),
                              (receipt, 'retry', ns.request(case))):
            with self.assertRaises(ValueError):
                ns.attempt(self.path, run_id, r, kind, call, self.limits, self.fake(), clock=self.clock)
        for name in sorted(ns.FORBIDDEN_DB_NAMES) + ['dart-006b3-other.sqlite3']:
            with self.assertRaises(ValueError):
                ns.start_run(self.path.with_name(name), 'user', 'mock', self.limits, self.clock())
            self.assertFalse(self.path.with_name(name).exists())
        for operator, source in (('someone', 'mock'), ('user', 'environment')):
            with self.assertRaises(ValueError):
                ns.start_run(self.path, operator, source, self.limits, self.clock())
        self.assertEqual(self.calls, [])

    def test_export_traces_flags_and_summaries_fixture(self):
        flagged_text = '모의 응답이다.\n- 계약금액: 7,777원\n\n투자자 유의사항:\n변동될 수 있음.'
        replies = iter([reply(), reply(flagged_text)])
        self.assertEqual(self.go(self.fake(replies)), 'all_attempted')
        folder = Path(self.temp, 'evidence')
        content = ns.export(self.path, folder)
        raw = (folder / 'outputs.json').read_bytes()
        self.assertNotIn(b'\r\n', raw)
        self.assertEqual((folder / 'SHA256SUMS.txt').read_text(encoding='ascii'),
                         f'{hashlib.sha256(raw).hexdigest()}  outputs.json\n')
        self.assertEqual(len(content['outputs']), 24)
        self.assertTrue(content['outputs'][0]['started_kst'].endswith('+09:00'))
        self.assertIn(content['outputs'][1]['receipt'], [f['receipt'] for f in content['flagged']])
        self.assertEqual(content['outputs'][1]['trace']['counts']['unsupported_number'], 1)
        target = Path(self.temp, 'summaries.json')
        rows = ns.build_summaries(self.path, 'docs/evidence/dart007b1/outputs.json', hashlib.sha256(raw).hexdigest(),
                                  target)
        self.assertEqual([r['receipt'] for r in rows], list(self.cases))
        self.assertEqual({r['origin'] for r in rows}, {'007b1'})
        self.assertNotIn(b'\r\n', target.read_bytes())
        loaded = ns.load_summaries(target)
        self.assertEqual(len(loaded), 24)
        for row in rows:
            for key in ('input_sha256', 'output_sha256', 'request_sha256'):
                self.assertRegex(row[key], r'^[0-9a-f]{64}$')

    def test_cli_requires_confirmation_stored_key_and_keeps_key_out_of_output(self):
        entry = self.enterContext(patch('dart_v2.new_sample_summary.fixed_path', return_value=self.path))
        base = ['--stage', '007b1', 'run', '--limits', '15', '250000', '500', '--operator', 'user']
        for args in (base + ['--stored-key'], base + ['--verified-free-unlinked'],
                     ['run', '--verified-free-unlinked', '--stored-key', '--limits', '15', '250000', '500',
                      '--operator', 'user']):
            with patch('sys.argv', ['new_sample_summary', *args]), self.assertRaises(SystemExit):
                ns.main()
        self.assertFalse(self.path.exists())
        key = self.enterContext(patch('dart_v2.new_sample_summary.load_key', return_value='mock.key'))
        self.enterContext(patch('dart_v2.new_sample_summary.time.sleep'))
        self.enterContext(patch('dart_v2.new_sample_summary._post', return_value=Response(403, {}, {})))
        printed = StringIO()
        with patch('sys.argv', ['new_sample_summary', *base, '--verified-free-unlinked', '--stored-key']), \
                redirect_stdout(printed):
            self.assertEqual(ns.main(), 2)
        key.assert_called_once()
        entry.assert_called_with(ns.DB_SPEC)
        self.assertNotIn('mock.key', printed.getvalue())
        self.assertNotIn(b'mock.key', self.path.read_bytes())
        self.assertNotIn(ns.KEY_ENV, os.environ)
        run, = ns.report(self.path)['runs']
        self.assertEqual((run['operator'], run['key_source'], run['stage']), ('user', 'stored-key', '007b1'))
        self.assertEqual(run['key_path'], '~/AppData/Local/invest-monitor/dart-v2-gemini.dpapi')
        self.assertEqual(len(ns.report(self.path)['rows']), 1)


if __name__ == '__main__':
    unittest.main()
