import json
import tempfile
import unittest
from collections import Counter
from unittest.mock import patch

from . import correction_block as cb
from . import grade_engine as ge
from . import replay
from .gemini_budget import Limits
from .gemini_contract import Response
from .test_candidate_summary import Clock
from .test_decision_compare import answer


class PolicyV3Test(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))

    def test_policy_file_is_pinned_and_older_files_unchanged(self):
        policy = cb.load_policy_v3()
        self.assertEqual((policy['critical_guard']['min_critical_probability'],
                          policy['low_confidence']['min_confidence'], policy['correction']['unresolved_original']),
                         (0.40, 0.55, 'pass_through'))
        self.assertNotIn(b'\r\n', cb.POLICY_V3.read_bytes())
        self.assertEqual(cb.file_hash(cb.FIXTURES / 'dart008_engine_policy.json'),
                         '1b9c368f59727eadfa279982adb59b8c20f2c54d69d91bf61c52fa52008bed4d')
        with self.assertRaises(ValueError):
            cb.load_policy_v3(pinned='0' * 64)

    def test_replay_on_the_stored_answers_gives_the_review_numbers(self):
        from . import grade_replay as gr
        from . import comprehensive_trial as ct
        old = gr.engine_inputs()
        self.assertEqual(len(old), 54)
        result = cb.replay_v3(old=old, new=None) if _has_010b_db() else None
        if result is None:
            self.skipTest('DART-010B database not present')
        self.assertEqual({k: result['tally']['combined'][k] for k in ('cases', 'wrong', 'review', 'critical_missed')},
                         {'cases': 112, 'wrong': 12, 'review': 26, 'critical_missed': 0})
        del ct


def _has_010b_db():
    from types import SimpleNamespace
    from .candidate_summary import fixed_path
    from . import comprehensive_trial as ct
    try:
        return fixed_path(SimpleNamespace(db_name=ct.DECISION_DB)).exists()
    except ValueError:
        return False


class BlockTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))

    def test_block_lists_items_only_and_limits_to_forty(self):
        text = '정정신고(보고)\n3. 정정사유 | 오기\n4. 정정사항\n정정항목 | 정정전 | 정정후\n'
        text += ''.join(f'항목{i} | {i},000 | {i},001\n' for i in range(45)) + '-\n'
        block = cb.diff_block(text)
        lines = block.splitlines()
        self.assertEqual(lines[0], cb.BLOCK_HEADER)
        self.assertEqual(lines[1], '- 항목: 항목0 | 정정 전: 0,000 | 정정 후: 0,001')
        self.assertEqual(len(lines), 1 + 40 + 1)
        self.assertEqual(lines[-1], '(추가 5항목 생략)')
        self.assertNotIn('오기', block)  # the reason is not part of the block
        self.assertIsNone(cb.diff_block('정정 표 없음'))

    def test_requests_are_pinned_and_only_append_the_block(self):
        requests = cb.frozen_requests()
        self.assertEqual(len(requests), 29)
        self.assertEqual(Counter(v['target']['group'] for v in requests.values()), {'new': 18, 'B': 4, 'C': 7})
        unavailable = [v['target']['seq'] for v in requests.values() if v['call'] is None]
        self.assertEqual(unavailable, [30])
        for receipt, v in requests.items():
            if v['call'] is None:
                continue
            control = json.loads(v['target']['control_call'].body)
            body = json.loads(v['call'].body)
            self.assertEqual(body['input'], control['input'] + '\n\n' + v['block'])
            self.assertEqual(body['questions'], control['questions'])
            for word in ('critical', 'exclude', 'normal', receipt):
                self.assertNotIn(word, v['block'])
            self.assertTrue(all(l.startswith('- 항목: ') or l.startswith('(추가 ') for l in v['block'].splitlines()[1:]))
        with self.assertRaises(ValueError):
            cb.frozen_requests('0' * 64)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(replay, 'gettempdir', return_value=self.temp))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))
        self.path = replay.test_directory() / cb.DB_NAME
        self.requests = cb.frozen_requests()
        self.limits = Limits(15, 250_000, 500)
        self.clock = Clock()
        self.calls = []

    def go(self, replies=None):
        def transport(url, body):
            self.calls.append((url, body, self.clock()))
            item = next(replies, None) if replies else None
            return item or answer('exclude', 0.8)
        run_id = cb.start_run(self.path, 'claude-code', 'mock', self.limits, self.clock(), self.requests)
        return cb.run(self.path, run_id, self.limits, transport, self.requests, clock=self.clock,
                      sleep=self.clock.sleep)

    def test_once_per_available_case_spaced_and_not_repeated(self):
        self.assertEqual(self.go(), 'all_attempted')
        self.assertEqual(len(self.calls), 28)
        gaps = [b[2] - a[2] for a, b in zip(self.calls, self.calls[1:])]
        self.assertGreaterEqual(min(gaps), cb.MIN_INTERVAL)
        rows = cb.report(self.path)['rows']
        self.assertEqual({r['request_format'] for r in rows}, {cb.REQUEST_FORMAT})
        self.assertEqual(self.go(), 'all_attempted')
        self.assertEqual(len(self.calls), 28)

    def test_stop_and_cap_and_other_databases(self):
        self.assertEqual(self.go(iter([None, Response(429, {}, {})])), 'stopped')
        self.assertEqual(self.go(), 'previous_stop_or_uncertain')
        self.assertEqual(len(self.calls), 2)
        for name in ('dart010-decision.sqlite3', 'dart-007c-decision.sqlite3'):
            with self.assertRaises(ValueError):
                cb.start_run(replay.test_directory() / name, 'claude-code', 'mock', self.limits, 0, self.requests)

    def test_evaluation_applies_the_three_criteria_on_the_same_set(self):
        self.assertEqual(self.go(), 'all_attempted')
        rows = cb.report(self.path)['rows']
        controls = {}
        for receipt, v in self.requests.items():
            controls[receipt] = (ge.EngineInput(receipt, 'c', 't', (), True, 'summarized', {},
                                                {'state': 'answered', 'choice': 'normal', 'confidence': 0.9,
                                                 'probabilities': {'exclude': 0.05, 'normal': 0.9,
                                                                   'critical': 0.05}}),
                                 v['target']['expected'])
        result = cb.evaluate(rows, self.requests, cb.load_policy_v3(), controls)
        self.assertEqual(result['same_set'], 28)
        self.assertEqual(len(result['unavailable']), 1)
        expected = Counter(c['expected'] for c in result['cases'] if c['block'])
        self.assertEqual(result['control']['wrong'], expected['exclude'] + expected['critical'])
        self.assertEqual(result['block']['wrong'], expected['normal'] + expected['critical'])
        crit = result['criteria']
        self.assertEqual(crit['1_wrong_reduced_by_3']['met'],
                         result['control']['wrong'] - result['block']['wrong'] >= 3)
        self.assertEqual(len(crit['2_newly_wrong_at_most_1']['cases']), expected['normal'])
        self.assertFalse(result['all_met'])
        json.dumps(result)


if __name__ == '__main__':
    unittest.main()
