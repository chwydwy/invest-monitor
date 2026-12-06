import hashlib
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from . import comprehensive_trial as ct
from . import grade_engine as ge
from . import grade_replay as gr
from . import replay
from .gemini_budget import Limits
from .gemini_contract import Response
from .test_candidate_summary import VALID, Clock, reply
from .test_decision_compare import answer


GRADING = next((p / 'docs' / 'DART-010-GRADING.md' for p in Path(__file__).resolve().parents
                if (p / 'docs' / 'DART-010-GRADING.md').exists()), Path('missing'))
CRITICAL = [6, 7, 37, 48, 50, 51, 57]
OVER_TPM = 19


class FixtureTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))

    def test_expected_is_pinned_and_matches_the_confirmed_counts(self):
        expected = ct.load_expected()
        self.assertEqual(list(expected), list(ct.load_cases()))
        self.assertEqual(Counter(i['grade'] for i in expected.values()), {'normal': 36, 'exclude': 15, 'critical': 7})
        self.assertEqual([i['seq'] for i in expected.values() if i['grade'] == 'critical'], CRITICAL)
        self.assertEqual(sorted(i['seq'] for i in expected.values() if i['is_correction']), sorted(ct.CHANGE_KIND))
        self.assertNotIn(b'\r\n', ct.EXPECTED.read_bytes())
        with self.assertRaises(ValueError):
            ct.load_expected(pinned='0' * 64)

    def test_expected_is_rebuilt_identically_from_the_grading_table(self):
        if not GRADING.exists():
            self.skipTest('grading document lives in the main checkout')
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp, 'e.json')
            ct.write_expected(GRADING, target)
            self.assertEqual(target.read_bytes(), ct.EXPECTED.read_bytes())

    def test_frozen_summaries_are_pinned_and_match_the_live_run(self):
        raw = ct.SUMMARIES.read_bytes()
        self.assertNotIn(b'\r\n', raw)
        summaries = ct.load_summaries()
        self.assertEqual(Counter(r['state'] for r in summaries.values()), {'summarized': 57, 'skipped': 1})
        self.assertEqual([r['seq'] for r in summaries.values() if r['state'] == 'skipped'], [OVER_TPM])
        self.assertEqual(len(ct.decision_requests(summaries)), 57)
        with self.assertRaises(ValueError):
            ct.load_summaries(pinned='0' * 64)

    def test_grading_parser_refuses_an_empty_confirmed_column(self):
        rows = '\n'.join(f'| {n} | a | b | 일반 | c | | {"" if n == 5 else "일반"} |' for n in range(1, 59))
        with self.assertRaises(ValueError):
            ct.parse_grading(rows)

    def test_summary_requests_are_pinned_and_carry_no_grade(self):
        cases = ct.frozen_summary_cases()
        with self.assertRaises(ValueError):
            ct.frozen_summary_cases('0' * 64)
        expected = ct.load_expected()
        over = [seq for seq, c in enumerate(cases.values(), 1)
                if ct.summary_request(c).estimated_input > 250_000]
        self.assertEqual(over, [OVER_TPM])
        for receipt, case in cases.items():
            body = ct.summary_request(case).body.decode('utf-8')
            self.assertIn('"maxOutputTokens":2048', body)
            for marker in ('critical', 'exclude', expected[receipt]['grade']):
                self.assertNotIn(f'"{marker}"', body)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(replay, 'gettempdir', return_value=self.temp))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))
        self.flash = replay.test_directory() / ct.FLASH_DB
        self.decide = replay.test_directory() / ct.DECISION_DB
        self.limits = Limits(15, 250_000, 500)
        self.clock = Clock()
        self.calls = []

    def flash_transport(self, replies=None):
        def transport(url, body):
            self.calls.append((url, body, self.clock()))
            self.assertEqual(ct.summary_report(self.flash)['rows'][-1]['state'], 'reserved')
            item = next(replies, None) if replies else None
            if isinstance(item, Exception):
                raise item
            return item or reply()
        return transport

    def summaries(self, replies=None):
        run_id = ct.start_summary_run(self.flash, 'claude-code', 'mock', self.limits, self.clock())
        return ct.summary_run(self.flash, run_id, self.limits, self.flash_transport(replies), clock=self.clock,
                              sleep=self.clock.sleep)

    def frozen(self):
        target = Path(self.temp, 'summaries.json')
        ct.build_summaries(self.flash, target)
        return ct.load_summaries(target, pinned=ct.file_hash(target))

    def test_summaries_skip_the_over_tpm_case_supplement_truncated_and_stay_spaced(self):
        replies = iter([None, reply(VALID[:20], finish='MAX_TOKENS')] + [None] * 60)
        self.assertEqual(self.summaries(replies), 'all_attempted')
        rows = ct.summary_report(self.flash)['rows']
        skipped = [r for r in rows if r['state'] == 'skipped']
        self.assertEqual([(r['seq'], r['reason']) for r in skipped], [(OVER_TPM, 'input_over_tpm')])
        self.assertEqual(len(self.calls), 57 + 1)
        self.assertEqual([r['seq'] for r in rows if r['kind'] == 'supplement'], [2])
        self.assertIn(b'"maxOutputTokens":4096', self.calls[-1][1])
        gaps = [b[2] - a[2] for a, b in zip(self.calls, self.calls[1:])]
        self.assertGreaterEqual(min(gaps), ct.FLASH_INTERVAL)
        summaries = self.frozen()
        self.assertEqual(Counter(r['state'] for r in summaries.values()), {'summarized': 57, 'skipped': 1})
        self.assertEqual(self.summaries(), 'all_attempted')
        self.assertEqual(len(self.calls), 58)

    def test_summary_stop_conditions_stop_and_block_later_runs(self):
        for status, reason in ((429, 'provider_rate_limit'), (403, 'permission'), (500, 'provider_transient')):
            with self.subTest(status=status):
                self.flash.unlink(missing_ok=True)
                self.calls.clear()
                self.assertEqual(self.summaries(iter([None, Response(status, {}, {})])), 'stopped')
                self.assertEqual(ct.summary_report(self.flash)['rows'][-1]['reason'], reason)
                self.assertEqual(self.summaries(), 'previous_stop_or_uncertain')
                self.assertEqual(len(self.calls), 2)

    def test_two_format_holds_in_a_row_stop_but_truncations_do_not(self):
        bad = reply('english only')
        self.assertEqual(self.summaries(iter([bad, bad])), 'consecutive_held')
        self.assertEqual(len(self.calls), 2)
        self.flash.unlink()
        self.calls.clear()
        cut = reply(VALID[:20], finish='MAX_TOKENS')
        self.assertEqual(self.summaries(iter([cut, cut, cut])), 'all_attempted')

    def test_summary_cap_and_other_databases(self):
        with patch.object(ct, 'FLASH_CAP', 3):
            self.assertEqual(self.summaries(), 'trial_cap')
        self.assertEqual(len(self.calls), 3)
        for name in ('dart-007b1-flash.sqlite3', ct.DECISION_DB):
            with self.assertRaises(ValueError):
                ct.start_summary_run(replay.test_directory() / name, 'claude-code', 'mock', self.limits, 0)

    def decisions(self, requests, replies=None):
        def transport(url, body):
            self.calls.append((url, body, self.clock()))
            item = next(replies, None) if replies else None
            return item or answer()
        run_id = ct.start_decision_run(self.decide, 'claude-code', 'mock', self.limits, self.clock(), requests,
                                       summaries_sha256='0' * 64)
        return ct.decision_run(self.decide, run_id, self.limits, transport, requests, clock=self.clock,
                               sleep=self.clock.sleep)

    def test_decisions_once_per_summarized_case_then_measure(self):
        self.assertEqual(self.summaries(), 'all_attempted')
        summaries = self.frozen()
        requests = ct.decision_requests(summaries)
        self.assertEqual(len(requests), 57)
        self.assertNotIn(list(ct.load_cases())[OVER_TPM - 1], requests)
        expected = ct.load_expected()
        for receipt, item in requests.items():
            body = item['call'].body.decode('utf-8')
            self.assertNotIn(receipt, body)
            self.assertNotIn('경계', body)
        self.calls.clear()
        replies = iter([answer('critical', 0.9), answer('exclude', 0.5)])
        self.assertEqual(self.decisions(requests, replies), 'all_attempted')
        self.assertEqual(len(self.calls), 57)
        self.assertEqual(self.decisions(requests), 'all_attempted')
        self.assertEqual(len(self.calls), 57)
        rows = ct.decision_report(self.decide)['rows']
        decisions = ct.decisions_of(rows, requests)
        policy = gr.load_policy()
        old = {k: v for k, v in gr.engine_inputs().items()}
        result = ct.measure(summaries, decisions, expected, requests, policy, old,
                            ct.summary_report(self.flash)['rows'], rows)
        self.assertEqual(result['overall']['cases'], 58)
        self.assertEqual(result['overall']['model_answered'], 57)
        self.assertEqual(result['overall']['review'], 2)   # #19 ai_unavailable, #2 low confidence 0.5
        held = {r['seq']: r for r in result['held_corrections']}
        self.assertEqual(held[19]['reasons'], ['ai_unavailable'])
        self.assertEqual(len(result['grid']), 50)
        self.assertEqual(result['independent_55']['cases'], 55)
        self.assertEqual(result['summary_quality']['flash_calls'], 57)
        self.assertEqual(result['summary_quality']['skipped'], [OVER_TPM])
        self.assertEqual(sum(result['by_type'][t]['cases'] for t in result['by_type']), 58)
        self.assertEqual(sum(result['by_change_kind'][k]['cases'] for k in result['by_change_kind']), 20)
        json.dumps(result)


class ChooseTest(unittest.TestCase):
    def cells(self, wrong, review=None):
        review = review or {}
        return {(a, b, m): {'combined': {'cases': 112, 'wrong': wrong.get((a, b, m), 10),
                                         'review': review.get((a, b, m), 10)}}
                for a in ct.R3_VALUES for b in ct.R4_VALUES for m in ct.CORRECTION_VALUES}

    def test_keep_current_when_best_is_within_one_wrong(self):
        chosen = ct.choose(self.cells({(0.20, 0.50, 'review'): 9}))
        self.assertEqual((chosen['choice'], chosen['reason'], chosen['best']),
                         (ct.CURRENT, 'keep_current', (0.20, 0.50, 'review')))

    def test_best_wins_by_two_and_review_limit_and_ties(self):
        chosen = ct.choose(self.cells({(0.40, 0.70, 'review'): 8, (0.20, 0.50, 'pass_through'): 7},
                                      {(0.20, 0.50, 'pass_through'): 29}))
        self.assertEqual((chosen['choice'], chosen['reason']), ((0.40, 0.70, 'review'), 'grid_best'))
        tie = ct.choose(self.cells({(0.40, 0.70, 'review'): 7, (0.35, 0.60, 'pass_through'): 7}))
        self.assertEqual(tie['choice'], (0.35, 0.60, 'pass_through'))
        none = ct.choose(self.cells({}, {k: 40 for k in self.cells({})}))
        self.assertIsNone(none['choice'])

    def test_tally_counts_wrong_and_risks(self):
        policy = ge.candidate_policy()
        def item(choice, conf=0.9):
            return ge.EngineInput('1', 'c', 't', (), False, 'summarized', {},
                                  {'state': 'answered', 'choice': choice, 'confidence': conf,
                                   'probabilities': {'exclude': 0.05, 'normal': 0.05, 'critical': 0.9}})
        pairs = [(ge.evaluate(item('normal'), policy), 'critical'), (ge.evaluate(item('critical'), policy), 'exclude'),
                 (ge.evaluate(item('normal'), policy), 'normal')]
        out = ct.tally(pairs)
        self.assertEqual((out['wrong'], out['critical_missed'], out['false_critical'], out['final_correct']),
                         (2, 1, 1, 1))


if __name__ == '__main__':
    unittest.main()
