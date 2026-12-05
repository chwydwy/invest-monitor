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

from . import decision_compare as dc
from . import new_sample_summary as ns
from . import replay
from .disclosure_type import CRITERIA_TYPES
from .gemini_budget import Limits
from .gemini_contract import Response
from .importance_eval import CHOICES, INSTRUCTIONS, load_criteria
from .test_candidate_summary import Clock


B2_ROUND3_SHA256 = 'a38e31a3400b67d9b80e2d98d8f3d7e4def72a6a0c497544d5f01ad3c447ab05'


def answer(choice='normal', confidence=0.7):
    rest = (1 - confidence) / 2
    probabilities = {g: (confidence if g == choice else rest) for g in ('exclude', 'normal', 'critical')}
    return Response(200, {}, {'answers': {'importance': {'type': 'choice', 'choice': choice, 'confidence': confidence,
                                                         'probabilities': probabilities}},
                              'usage': {'total_input_tokens': 900, 'total_output_tokens': 0, 'total_tokens': 900}})


class RequestTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.requests = dc.frozen_requests()

    def test_batches_order_and_pin(self):
        keys = list(self.requests)
        self.assertEqual(len(keys), 78)
        self.assertEqual(Counter(b for b, _ in keys), {'A': 24, 'B': 24, 'C': 30})
        self.assertEqual([b for b, _ in keys], ['A'] * 24 + ['B'] * 24 + ['C'] * 30)
        self.assertEqual([r for b, r in keys if b == 'A'], list(ns.load_cases()))
        self.assertEqual([r for b, r in keys if b == 'B'], list(ns.load_cases()))
        with self.assertRaises(ValueError):
            dc.frozen_requests('0' * 64)

    def test_v2_is_unchanged_and_v3_only_appends_type_criteria(self):
        criteria = load_criteria()
        for (batch, receipt), item in self.requests.items():
            body = json.loads(item['call'].body)
            question = body['questions']['importance']
            self.assertEqual(question['criteria'], CHOICES)
            if batch == 'A':
                self.assertEqual(question['instructions'], INSTRUCTIONS)
                v3 = json.loads(self.requests[('B', receipt)]['call'].body)
                self.assertEqual(v3['input'], body['input'])
            else:
                self.assertTrue(question['instructions'].startswith(INSTRUCTIONS))
                for key in item['types']:
                    text = criteria['types'][key]['text'].strip()
                    if text:
                        self.assertIn(text, question['instructions'])
        same = [r for (b, r), v in self.requests.items() if b == 'B' and v['call'] == self.requests[('A', r)]['call']]
        self.assertEqual(same, ['20260401801656'])  # #24 LG, type other: v3 equals v2, both are still called

    def test_old_batch_uses_the_pinned_b2_inputs(self):
        old = dc.old_cases()
        self.assertEqual(len(old), 30)
        b2 = dc.b2_requests()
        for receipt, item in old.items():
            v3 = json.loads(self.requests[('C', receipt)]['call'].body)
            self.assertEqual(v3['input'], json.loads(b2[receipt].body)['input'])

    def test_requests_carry_no_receipt_grade_type_key_rule_state_or_borderline(self):
        expected_new = ns.load_expected()
        statuses = {v['status'] for v in load_criteria()['types'].values()}
        for (batch, receipt), item in self.requests.items():
            text = item['call'].body.decode('utf-8')
            body = json.loads(text)
            free_text = body['input'] + body['questions']['importance']['instructions']
            self.assertNotIn(receipt, text)
            for word in ('critical', 'normal', 'exclude', 'expected', 'grade', 'borderline', 'rule'):
                self.assertNotIn(word, free_text)
            for key in CRITERIA_TYPES:
                self.assertNotIn(key, text)
            for status in statuses | {'정정원칙', '경계'}:
                if len(status) > 2:
                    self.assertNotIn(status, free_text)
            self.assertNotIn('"제안"', text)
            if receipt in expected_new:
                self.assertNotIn(f'"{expected_new[receipt]["grade"]}"', body['input'])

    def test_frozen_b2_round3_answers(self):
        self.assertEqual(hashlib.sha256(dc.B2_ROUND3.read_bytes()).hexdigest(), B2_ROUND3_SHA256)
        self.assertNotIn(b'\r\n', dc.B2_ROUND3.read_bytes())
        answers = dc.load_b2_round3()
        self.assertEqual(list(answers), list(dc.b2_requests()))
        with tempfile.TemporaryDirectory() as temp:
            fake = Path(temp, 'outputs.json')
            fake.write_text('{}', encoding='utf-8')
            with self.assertRaises(ValueError):
                dc.write_b2_round3(fake, Path(temp, 'out.json'))

    def test_plan_fits_the_limits(self):
        plan = dc.plan()
        self.assertEqual((plan['calls'], plan['cap'], plan['requests_sha256']), (78, 80, dc.REQUESTS_HASH))
        self.assertLess(plan['max_estimated_input'], 250_000)


class CompareRunTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(replay, 'gettempdir', return_value=self.temp))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))
        self.path = replay.test_directory() / dc.DB_NAME
        self.requests = dc.frozen_requests()
        self.limits = Limits(200, 1_000_000, 10_000)
        self.clock = Clock()
        self.calls = []

    def go(self, transport):
        run_id = dc.start_run(self.path, 'claude-code', 'mock', self.limits, self.clock(), self.requests)
        return dc.run(self.path, run_id, self.limits, transport, self.requests, clock=self.clock,
                      sleep=self.clock.sleep)

    def fake(self, replies=None):
        def transport(url, body):
            self.calls.append((url, body, self.clock()))
            self.assertEqual(dc.report(self.path)['rows'][-1]['state'], 'reserved')
            item = next(replies, None) if replies else None
            item = item or answer()
            if isinstance(item, Exception):
                raise item
            return item
        return transport

    def test_seventy_eight_calls_once_each_spaced_and_recorded(self):
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        data = dc.report(self.path)
        rows = data['rows']
        self.assertEqual(len(self.calls), 78)
        self.assertEqual([(r['batch'], r['receipt']) for r in rows], list(self.requests))
        for row, (url, body, _) in zip(rows, self.calls):
            self.assertTrue(url.endswith('/v1beta/decisions'))
            self.assertEqual(row['request_hash'], hashlib.sha256(body).hexdigest())
            self.assertEqual(row['state'], 'answered')
        self.assertEqual({r['prompt_version'] for r in rows if r['batch'] == 'A'}, {'dart006-decision-v2'})
        self.assertEqual({r['prompt_version'] for r in rows if r['batch'] != 'A'}, {'dart007-decision-v3'})
        gaps = [b[2] - a[2] for a, b in zip(self.calls, self.calls[1:])]
        self.assertGreaterEqual(min(gaps), dc.MIN_INTERVAL)
        run, = data['runs']
        self.assertEqual((run['attempt_cap'], run['calls'], run['requests_sha256'], run['criteria_sha256']),
                         (80, 78, dc.REQUESTS_HASH, dc.CRITERIA_SHA256))
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        self.assertEqual(len(self.calls), 78)

    def test_stop_conditions_stop_at_once_and_block_later_runs(self):
        for name, item, reason in (
            ('401', Response(401, {}, {}), 'authentication'),
            ('403', Response(403, {}, {}), 'permission'),
            ('429', Response(429, {}, {}), 'provider_rate_limit'),
            ('500', Response(500, {}, {}), 'provider_transient'),
            ('timeout', TimeoutError(), 'timeout'),
            ('network', ConnectionResetError(), 'network_error'),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as temp, \
                    patch.object(replay, 'gettempdir', return_value=temp):
                self.path = replay.test_directory() / dc.DB_NAME
                self.calls = []
                self.assertEqual(self.go(self.fake(iter([item]))), 'stopped')
                self.assertEqual([(r['state'], r['reason']) for r in dc.report(self.path)['rows']],
                                 [('stopped', reason)])
                self.assertEqual(self.go(self.fake()), 'previous_stop_or_uncertain')
                self.assertEqual(len(self.calls), 1)

    def test_two_contract_failures_in_a_row_stop(self):
        bad = Response(200, {}, {'answers': {}, 'usage': {'total_output_tokens': 0}})
        self.assertEqual(self.go(self.fake(iter([bad, answer(), bad, bad]))), 'consecutive_invalid')
        self.assertEqual([r['state'] for r in dc.report(self.path)['rows']],
                         ['invalid', 'answered', 'invalid', 'invalid'])
        self.assertEqual(self.go(self.fake()), 'consecutive_invalid')
        self.assertEqual(len(self.calls), 4)

    def test_cap_interval_and_crash_after_reservation(self):
        run_id = dc.start_run(self.path, 'user', 'mock', self.limits, self.clock(), self.requests)
        (k1, i1), (k2, i2), (k3, i3) = list(self.requests.items())[:3]
        self.assertEqual(dc.attempt(self.path, run_id, *k1, i1['call'], self.limits, self.fake(), self.requests,
                                    clock=self.clock), 'answered')
        self.clock.now += 5
        self.assertEqual(dc.attempt(self.path, run_id, *k2, i2['call'], self.limits, self.fake(), self.requests,
                                    clock=self.clock), 'interval')
        self.clock.now += 10
        with patch.object(dc, 'ATTEMPT_CAP', 1):
            self.assertEqual(dc.attempt(self.path, run_id, *k2, i2['call'], self.limits, self.fake(), self.requests,
                                        clock=self.clock), 'trial_cap')

        def crash(url, body):
            self.calls.append(url)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            dc.attempt(self.path, run_id, *k3, i3['call'], self.limits, crash, self.requests, clock=self.clock)
        self.clock.now += 20
        self.assertEqual(dc.attempt(self.path, run_id, *k2, i2['call'], self.limits, self.fake(), self.requests,
                                    clock=self.clock), 'previous_stop_or_uncertain')
        self.assertEqual(len(self.calls), 2)

    def test_altered_requests_and_earlier_databases_are_rejected(self):
        run_id = dc.start_run(self.path, 'user', 'mock', self.limits, self.clock(), self.requests)
        (batch, receipt), item = next(iter(self.requests.items()))
        other = self.requests[('B', receipt)]['call']
        for b, r, call in (('A', receipt, other), ('D', receipt, item['call']), ('A', '00000000000000', item['call'])):
            with self.assertRaises(ValueError):
                dc.attempt(self.path, run_id, b, r, call, self.limits, self.fake(), self.requests, clock=self.clock)
        for name in sorted(dc.FORBIDDEN_DB_NAMES) + ['dart-007b2-other.sqlite3']:
            with self.assertRaises(ValueError):
                dc.start_run(self.path.with_name(name), 'user', 'mock', self.limits, self.clock(), self.requests)
            self.assertFalse(self.path.with_name(name).exists())
        self.assertEqual(self.calls, [])

    def test_comparison_splits_changes_and_same_request_pairs(self):
        expected = {r: i['grade'] for r, i in ns.load_expected().items()}
        receipts = list(expected)
        # v2 answers 'normal' everywhere; v3 answers the expected grade except for #1 (expected normal -> critical).
        replies = [answer('normal') for _ in receipts]
        replies += [answer('critical' if i == 0 else expected[r]) for i, r in enumerate(receipts)]
        self.assertEqual(self.go(self.fake(iter(replies))), 'all_attempted')
        result = dc.compare(dc.report(self.path)['rows'], self.requests)
        a, b = result['batches']['A'], result['batches']['B']
        self.assertEqual((a['scored'], a['agreed']), (24, 17))
        self.assertEqual((b['scored'], b['agreed']), (24, 23))
        self.assertEqual(len(a['critical_misses']), 4)
        self.assertEqual(b['false_alarms'], [{'receipt': receipts[0], 'expected': 'normal'}])
        changes = Counter(c['change'] for c in result['changed_new'])
        self.assertEqual(changes, {'wrong_to_right': 7, 'right_to_wrong': 1})
        split = result['split_new']
        self.assertEqual(sum(g['cases'] for g in split['rule'].values()), 24)
        self.assertEqual(split['borderline']['borderline']['cases'], 12)
        self.assertEqual(sum(g['v3_agreed'] for g in split['rule'].values()), 23)
        self.assertEqual(result['batches']['C']['scored'], 30)
        self.assertEqual(result['batches']['B2_round3_v2_old']['scored'], 30)
        groups = Counter(s['group'] for s in result['same_request'])
        self.assertEqual(groups['new'], 1)
        self.assertGreaterEqual(groups['old'], 1)
        self.assertEqual(result['review_rule'], 'unset')
        self.assertIn('wrong', b)

    def test_export_with_lf_and_hash_list(self):
        self.assertEqual(self.go(self.fake()), 'all_attempted')
        folder = Path(self.temp, 'evidence')
        rows = dc.export(self.path, folder)
        raw = (folder / 'outputs.json').read_bytes()
        self.assertNotIn(b'\r\n', raw)
        self.assertEqual((folder / 'SHA256SUMS.txt').read_text(encoding='ascii'),
                         f'{hashlib.sha256(raw).hexdigest()}  outputs.json\n')
        content = json.loads(raw)
        self.assertEqual((len(rows), len(content['inputs'])), (78, 78))
        self.assertIn('comparison', content)

    def test_cli_requires_confirmation_stored_key_and_keeps_key_out_of_output(self):
        self.enterContext(patch('dart_v2.decision_compare.fixed_path', return_value=self.path))
        base = ['run', '--limits', '200', '1000000', '10000', '--operator', 'user']
        for args in (base + ['--stored-key'], base + ['--verified-free-unlinked']):
            with patch('sys.argv', ['decision_compare', *args]), self.assertRaises(SystemExit):
                dc.main()
        self.assertFalse(self.path.exists())
        key = self.enterContext(patch('dart_v2.decision_compare.load_key', return_value='mock.key'))
        self.enterContext(patch('dart_v2.decision_compare.time.sleep'))
        self.enterContext(patch('dart_v2.decision_compare._post', return_value=Response(403, {}, {})))
        printed = StringIO()
        with patch('sys.argv', ['decision_compare', *base, '--verified-free-unlinked', '--stored-key']), \
                redirect_stdout(printed):
            self.assertEqual(dc.main(), 2)
        key.assert_called_once()
        self.assertNotIn('mock.key', printed.getvalue())
        self.assertNotIn(b'mock.key', self.path.read_bytes())
        self.assertNotIn(dc.KEY_ENV, os.environ)
        run, = dc.report(self.path)['runs']
        self.assertEqual((run['operator'], run['key_source'], run['key_path']),
                         ('user', 'stored-key', '~/AppData/Local/invest-monitor/dart-v2-gemini.dpapi'))
        self.assertEqual(len(dc.report(self.path)['rows']), 1)


if __name__ == '__main__':
    unittest.main()
