import hashlib
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import decision_trial as dt
from . import importance_eval as ie
from . import replay
from .gemini_budget import Limits
from .gemini_contract import Response
from .test_candidate_summary import Clock
from .test_importance_eval import mock_decision


CASE_16 = '20260326000976'
SUMMARY_16 = ('롯데케미칼은 대산공장 사업을 물적분할해 신설회사를 설립하기로 결정했습니다.\n'
              '- 분할기일: 2026-06-01\n- 신설회사 자산총계: 1,939,115,416,179원\n\n'
              '투자자 유의사항:\n분할 일정은 변경될 수 있습니다.')
GRADE_WORDS = ('critical', 'normal', 'exclude', '확정 등급', 'expected', 'unsupported_number', 'unknown_as_zero',
               'supported_converted', '기대 등급', '합의표', '경계 사례', 'b1s', 'dart005')


def with_supplement(folder):
    """Candidate summaries fixture where #16 holds a (mock) supplement summary."""
    data = json.loads(ie.CANDIDATE_SUMMARIES.read_text(encoding='utf-8'))
    for row in data['summaries']:
        if row['receipt'] == CASE_16:
            row.update(state='summarized', reason='shape_valid', finish_reason='STOP', origin='b1s',
                       max_output_tokens=2048, output=SUMMARY_16, output_sha256=ie.digest(SUMMARY_16))
    path = Path(folder, 'dart006b_summaries.json')
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    original = ie.load_candidate_summaries
    return patch.object(ie, 'load_candidate_summaries', lambda path=path: original(path))


class DecisionInputTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.temp = self.enterContext(tempfile.TemporaryDirectory())

    def test_thirty_cases_in_b2_order_with_the_supplement_for_16(self):
        requests = ie.b2_requests()
        self.assertEqual(len(requests), 30)
        self.assertEqual(dt.frozen_requests(), requests)
        real = ie.load_candidate_summaries()[CASE_16]
        self.assertEqual((real['origin'], real['max_output_tokens']), ('b1s', 2048))
        self.enterContext(with_supplement(self.temp))
        cases = ie.b2_cases()
        order = list(ie.load_summaries()) + list(ie.load_inputs())
        self.assertEqual(list(cases), order)
        self.assertEqual(cases[CASE_16]['origin'], 'b1s')
        self.assertEqual(set(cases), set(ie.load_expected()))

    def test_requests_hold_summary_and_verified_numbers_but_no_answer_key_or_flags(self):
        self.enterContext(with_supplement(self.temp))
        cases = ie.b2_cases()
        requests = ie.b2_requests(cases)
        calibration = Path(__file__).with_name('fixtures').joinpath('dart006_expected.json').read_text(
            encoding='utf-8')
        for receipt, call in requests.items():
            body = call.body.decode('utf-8')
            text = json.loads(body)['input']
            self.assertIn(cases[receipt]['summary'].strip(), text)
            self.assertNotIn(receipt, body)
            self.assertNotIn(calibration, body)
            for word in GRADE_WORDS:
                self.assertNotIn(word, text, (receipt, word))
            question = json.loads(body)['questions']['importance']
            self.assertEqual((question['instructions'], question['criteria']), (ie.INSTRUCTIONS, ie.CHOICES))
        # DART-005 cases keep their DART-006 stage-1 requests exactly.
        for receipt, item in ie.load_summaries().items():
            self.assertEqual(requests[receipt], ie.decision_request(item['case'], item['summary']))
        # Candidates list only supported / supported_converted numbers.
        altogen = json.loads(requests['20261006000329'].body)['input']
        numbers = altogen.split('[Python 검증 수치]')[1]
        self.assertNotIn('50000000000 ', numbers + ' ')
        self.assertIn('- 수치: 12500000000 원', numbers)
        hyundai = json.loads(requests['20261204800252'].body)['input']
        self.assertIn('- 수치: 5546200000000 원', hyundai)
        self.assertEqual(cases['20261006000329']['flags'], {'unsupported_number': 2, 'unknown_as_zero': 1})
        self.assertEqual(cases['20261123000211']['flags'], {'unknown_as_zero': 1})

    def test_summary_fixture_is_checked_against_inputs_and_hashes(self):
        data = json.loads(ie.CANDIDATE_SUMMARIES.read_text(encoding='utf-8'))
        self.assertEqual(data['source_sha256'],
                         'dc2c9b850b6f86ceb9a83e338837e18be7afe5ec9f46ef9014cecfe27f9e00c0')
        data['summaries'][0]['output'] += ' 추가'
        path = Path(self.temp, 'bad.json')
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'output hash'):
            ie.load_candidate_summaries(path)
        data['summaries'].reverse()
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'follow'):
            ie.load_candidate_summaries(path)


class DecisionTrialTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(replay, 'gettempdir', return_value=self.temp))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))
        self.enterContext(with_supplement(self.temp))
        self.path = replay.test_directory() / dt.DB_NAME
        self.requests = dt.frozen_requests(dt.requests_digest(ie.b2_requests()))
        self.expected = ie.load_expected()
        self.limits = Limits(200, 50_000, 10_000)
        self.clock = Clock()
        self.calls = []

    def go(self, transport):
        run_id = dt.start_run(self.path, 'claude-code', 'mock', self.limits, self.clock(), self.requests)
        return dt.run(self.path, run_id, self.limits, transport, self.requests, clock=self.clock,
                      sleep=self.clock.sleep)

    def fake(self, replies=None, choose=None):
        def transport(url, body):
            self.calls.append((url, body, self.clock()))
            self.assertEqual(dt.report(self.path)['rows'][-1]['state'], 'reserved')
            if replies is not None:
                item = next(replies)
                if isinstance(item, Exception):
                    raise item
                return item
            receipt = next(r for r, c in self.requests.items() if c.body == body)
            grade = choose(receipt, len(self.calls)) if choose else self.expected[receipt]
            return Response(200, {}, mock_decision(grade))
        return transport

    def test_unpinned_or_changed_requests_are_refused(self):
        with patch.object(dt, 'REQUESTS_HASH', None), self.assertRaises(ValueError):
            dt.frozen_requests()
        with self.assertRaises(ValueError):
            dt.frozen_requests('0' * 64)
        with self.assertRaises(ValueError):  # the mock #16 summary is not the pinned one
            dt.frozen_requests(dt.REQUESTS_HASH)

    def test_three_rounds_in_order_once_each_spaced_and_recorded(self):
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        rows = dt.report(self.path)['rows']
        self.assertEqual(len(self.calls), 90)
        order = list(self.requests)
        self.assertEqual([(r['round'], r['receipt']) for r in rows],
                         [(n, receipt) for n in (1, 2, 3) for receipt in order])
        for row, (url, body, _) in zip(rows, self.calls):
            self.assertTrue(url.endswith('/v1beta/decisions'))
            self.assertEqual(row['request_hash'], hashlib.sha256(body).hexdigest())
            self.assertEqual(row['state'], 'answered')
            self.assertEqual(row['choice'], self.expected[row['receipt']])
            self.assertEqual(json.loads(row['tier_fields']), [])
        gaps = [b[2] - a[2] for a, b in zip(self.calls, self.calls[1:])]
        self.assertGreaterEqual(min(gaps), dt.MIN_INTERVAL)
        run, = dt.report(self.path)['runs']
        self.assertEqual((run['attempt_cap'], run['rounds'], run['cases'], run['operator'], run['key_source']),
                         (100, 3, 30, 'claude-code', 'mock'))
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        self.assertEqual(len(self.calls), 90)

    def test_cap_and_interval_are_enforced_by_the_ledger(self):
        run_id = dt.start_run(self.path, 'user', 'mock', self.limits, self.clock(), self.requests)
        first, second = list(self.requests.items())[:2]
        self.assertEqual(dt.attempt(self.path, run_id, 1, 1, *first, self.limits, self.fake(), self.requests,
                                    clock=self.clock), 'answered')
        self.clock.now += 5
        self.assertEqual(dt.attempt(self.path, run_id, 1, 2, *second, self.limits, self.fake(), self.requests,
                                    clock=self.clock), 'interval')
        with patch.object(dt, 'ATTEMPT_CAP', 1):
            self.clock.now += 20
            self.assertEqual(dt.attempt(self.path, run_id, 1, 2, *second, self.limits, self.fake(),
                                        self.requests, clock=self.clock), 'trial_cap')
        with self.assertRaises(ValueError):
            dt.attempt(self.path, run_id, 4, 2, *second, self.limits, self.fake(), self.requests, clock=self.clock)
        self.assertEqual(len(self.calls), 1)

    def test_stop_conditions_stop_at_once_and_block_later_runs(self):
        output = mock_decision('normal', output_tokens=3)
        for name, item, reason in (
            ('401', Response(401, {}, {}), 'authentication'),
            ('403', Response(403, {}, {}), 'permission'),
            ('429', Response(429, {}, {}), 'provider_rate_limit'),
            ('500', Response(500, {}, {}), 'provider_transient'),
            ('output', Response(200, {}, output), 'output_tokens'),
            ('timeout', TimeoutError(), 'timeout'),
            ('network', ConnectionResetError(), 'network_error'),
        ):
            with self.subTest(name):
                self.path = replay.test_directory() / f'b2-{name}.sqlite3'
                self.calls = []
                self.assertEqual(self.go(self.fake(iter([item]))), 'stopped')
                self.assertEqual([(r['state'], r['reason']) for r in dt.report(self.path)['rows']],
                                 [('stopped', reason)])
                self.assertEqual(self.go(self.fake()), 'previous_stop_or_uncertain')
                self.assertEqual(len(self.calls), 1)

    def test_invalid_is_not_recalled_and_two_in_a_row_stop(self):
        bad = Response(200, {}, {'answers': {'importance': {'type': 'choice', 'choice': 'urgent'}}})
        good = Response(200, {}, mock_decision('normal'))
        self.assertEqual(self.go(self.fake(iter([bad, good, bad, bad]))), 'consecutive_invalid')
        rows = dt.report(self.path)['rows']
        self.assertEqual([r['state'] for r in rows], ['invalid', 'answered', 'invalid', 'invalid'])
        self.assertEqual(rows[0]['reason'], 'invalid_choice')
        self.assertEqual(self.go(self.fake()), 'consecutive_invalid')
        self.assertEqual(len(self.calls), 4)

    def test_crash_after_reservation_refuses_replay(self):
        def crash(url, body):
            self.calls.append(url)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.go(crash)
        self.assertEqual(self.go(self.fake()), 'previous_stop_or_uncertain')
        self.assertEqual(len(self.calls), 1)

    def test_earlier_trial_databases_are_refused(self):
        for name in dt.FORBIDDEN_DB_NAMES:
            with self.assertRaises(ValueError):
                dt.start_run(self.path.with_name(name), 'user', 'mock', self.limits, self.clock(), self.requests)
            self.assertFalse(self.path.with_name(name).exists())

    def test_rounds_report_stability_distributions_mismatches_and_flags(self):
        def choose(receipt, n):
            if receipt == '20260807800602' and n > 30:   # critical: answered normal in rounds 2-3
                return 'normal'
            if receipt == '20261203800147':              # exclude: always normal
                return 'normal'
            return self.expected[receipt]
        self.assertEqual(self.go(self.fake(choose=choose)), 'all_attempted')
        rows = dt.report(self.path)['rows']
        flags = {r: c['flags'] for r, c in ie.b2_cases().items() if c['flags']}
        report = ie.evaluate_rounds(self.requests, rows, self.expected, flags)
        self.assertEqual(report['review_rule'], 'unset')
        self.assertEqual(report['rounds'][1]['agreed'], 29)
        self.assertEqual(report['rounds'][2]['critical_misses'], [{'receipt': '20260807800602', 'choice': 'normal'}])
        self.assertEqual(report['rounds'][3]['scored'], 30)
        self.assertEqual(report['unstable'], ['20260807800602'])
        self.assertEqual(report['cases']['20260807800602']['choices'], {1: 'critical', 2: 'normal', 3: 'normal'})
        self.assertEqual([m['receipt'] for m in report['mismatches']], ['20260807800602', '20261203800147'])
        self.assertEqual(sum(report['distribution']['confidence']['incorrect'].values()), 5)
        self.assertEqual(sum(report['distribution']['confidence']['correct'].values()), 85)
        self.assertEqual(report['distribution']['chosen_probability']['correct'], {'0.8-0.9': 85})
        self.assertEqual(set(report['flagged']), {'20261006000329', '20261123000211'})
        self.assertEqual(report['not_requested'], [])

    def test_missing_case_16_is_reported_as_critical_excluded(self):
        requests = {r: c for r, c in self.requests.items() if r != CASE_16}
        rows = [{'round': 1, 'receipt': r, 'response': mock_decision(self.expected[r])} for r in requests]
        report = ie.evaluate_rounds(requests, rows, self.expected)
        self.assertEqual(report['rounds'][1]['critical_excluded'], [{'receipt': CASE_16, 'reason': 'missing'}])
        self.assertEqual(report['not_requested'], [CASE_16])

    def test_export_has_inputs_calls_and_hashes_with_lf(self):
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        folder = Path(self.temp, 'evidence')
        rows = dt.export(self.path, folder)
        raw = (folder / 'outputs.json').read_bytes()
        self.assertNotIn(b'\r\n', raw)
        self.assertEqual((folder / 'SHA256SUMS.txt').read_text(encoding='ascii'),
                         f'{hashlib.sha256(raw).hexdigest()}  outputs.json\n')
        data = json.loads(raw)
        self.assertEqual(len(data['inputs']), 30)
        self.assertEqual(len(rows), 90)
        self.assertEqual(data['inputs'][0]['request_sha256'], rows[0]['request_hash'])
        self.assertTrue(rows[0]['started_kst'].endswith('+09:00'))

    def test_cli_requires_confirmation_stored_key_and_keeps_key_out_of_output(self):
        self.enterContext(patch('dart_v2.decision_trial.fixed_path', return_value=self.path))
        self.enterContext(patch.object(dt, 'REQUESTS_HASH', dt.requests_digest(self.requests)))
        for args in (['run', '--limits', '200', '50000', '10000', '--stored-key', '--operator', 'user'],
                     ['run', '--verified-free-unlinked', '--limits', '200', '50000', '10000', '--operator', 'user']):
            with patch('sys.argv', ['decision_trial', *args]), self.assertRaises(SystemExit):
                dt.main()
        self.assertFalse(self.path.exists())
        key = self.enterContext(patch('dart_v2.decision_trial.load_key', return_value='mock.key'))
        self.enterContext(patch('dart_v2.decision_trial.time.sleep'))
        self.enterContext(patch('dart_v2.decision_trial._post', return_value=Response(403, {}, {})))
        printed = StringIO()
        with patch('sys.argv', ['decision_trial', 'run', '--verified-free-unlinked', '--limits', '200', '50000',
                                '10000', '--stored-key', '--operator', 'claude-code']), redirect_stdout(printed):
            self.assertEqual(dt.main(), 2)
        key.assert_called_once()
        self.assertNotIn('mock.key', printed.getvalue())
        self.assertNotIn(b'mock.key', self.path.read_bytes())
        self.assertNotIn(dt.KEY_ENV, os.environ)
        run, = dt.report(self.path)['runs']
        self.assertEqual((run['operator'], run['key_source']), ('claude-code', 'stored-key'))


if __name__ == '__main__':
    unittest.main()
