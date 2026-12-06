import builtins
import hashlib
import json
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import grade_engine as ge
from . import grade_replay as gr


def item(choice='normal', confidence=0.7, critical=0.2, *, state='answered', summary='summarized',
         correction=False, flags=None):
    rest = round(1 - confidence - critical, 10) if choice != 'critical' else round(1 - confidence, 10)
    if choice == 'critical':
        probabilities = {'critical': confidence, 'normal': rest, 'exclude': 0.0}
    else:
        probabilities = {choice: confidence, 'critical': critical,
                         ({'exclude', 'normal'} - {choice}).pop(): rest}
    decision = {'state': state}
    if state == 'answered':
        decision |= {'choice': choice, 'confidence': confidence, 'probabilities': probabilities}
    return ge.EngineInput(receipt_no='20260101000001', company='모의', title='[기재정정]모의' if correction else '모의',
                          types=('other',), is_correction=correction, summary_state=summary,
                          number_flags=flags or {}, decision=decision, meta={'prompt_version': 'v3'})


NULL = ge.candidate_policy()


class EngineRuleTest(unittest.TestCase):
    def test_r1_every_failure_path_is_review_never_exclude(self):
        cases = [item(summary='held'), item(summary='missing'), item(state='invalid'), item(state='missing'),
                 item(state='error'), item('exclude', summary='held'), item('exclude', state='invalid')]
        broken = ge.EngineInput('1', 'x', 't', ('other',), False, 'summarized', {},
                                {'state': 'answered', 'choice': 'exclude', 'confidence': 2.0,
                                 'probabilities': {'exclude': 1.0, 'normal': 0.0, 'critical': 0.0}})
        for case in cases + [broken]:
            for policy in (NULL, ge.candidate_policy(0.3, 0.6, 'review')):
                result = ge.evaluate(case, policy)
                self.assertEqual((result.final_grade, result.model_grade, result.reasons),
                                 ('review', None, ('ai_unavailable',)))
                self.assertNotEqual(result.final_grade, 'exclude')

    def test_r2_baseline_is_the_model_grade(self):
        for choice in ge.GRADES:
            result = ge.evaluate(item(choice, 0.6, 0.1 if choice != 'critical' else 0.6), NULL)
            self.assertEqual((result.final_grade, result.model_grade, result.reasons), (choice, choice, ()))

    def test_r3_boundary_and_critical_model_untouched(self):
        policy = ge.candidate_policy(0.30, None)
        self.assertEqual(ge.evaluate(item(critical=0.30), policy).reasons, ('critical_guard',))
        self.assertEqual(ge.evaluate(item(critical=0.2999), policy).reasons, ())
        self.assertEqual(ge.evaluate(item(critical=0.3001), policy).final_grade, 'review')
        self.assertEqual(ge.evaluate(item('critical', 0.6), ge.candidate_policy(0.0, None)).final_grade, 'critical')

    def test_r4_boundary(self):
        policy = ge.candidate_policy(None, 0.60)
        self.assertEqual(ge.evaluate(item(confidence=0.60), policy).reasons, ())
        self.assertEqual(ge.evaluate(item(confidence=0.5999), policy).reasons, ('low_confidence',))
        self.assertEqual(ge.evaluate(item(confidence=0.6001, critical=0.1), policy).final_grade, 'normal')

    def test_order_and_all_reasons_listed(self):
        result = ge.evaluate(item(confidence=0.5, critical=0.4, correction=True), ge.candidate_policy(0.3, 0.6, 'review'))
        self.assertEqual(result.reasons, ('critical_guard', 'low_confidence', 'correction_unresolved'))
        self.assertEqual((result.final_grade, result.model_grade), ('review', 'normal'))

    def test_null_settings_are_inactive(self):
        result = ge.evaluate(item(confidence=0.34, critical=0.33), NULL)
        self.assertEqual((result.final_grade, result.reasons), ('normal', ()))

    def test_r5_pass_through_and_review(self):
        corr = item('exclude', 0.7, 0.1, correction=True)
        passed = ge.evaluate(corr, NULL)
        self.assertEqual((passed.final_grade, passed.reasons, passed.annotations),
                         ('exclude', (), {'correction_unlinked': True}))
        reviewed = ge.evaluate(corr, ge.candidate_policy(correction='review'))
        self.assertEqual((reviewed.final_grade, reviewed.reasons), ('review', ('correction_unresolved',)))
        self.assertEqual(ge.evaluate(item(), ge.candidate_policy(correction='review')).reasons, ())

    def test_number_flags_never_change_the_grade(self):
        flags = {'unsupported_number': 2, 'unknown_as_zero': 1}
        for policy in (NULL, ge.candidate_policy(0.3, 0.6)):
            plain, flagged = ge.evaluate(item(), policy), ge.evaluate(item(flags=flags), policy)
            self.assertEqual((plain.final_grade, plain.reasons), (flagged.final_grade, flagged.reasons))
            self.assertEqual(flagged.annotations, {'number_flags': flags})

    def test_export_uses_exact_decimal_strings_and_null(self):
        record = ge.to_record(ge.evaluate(item(confidence=0.6597697235174577, critical=0.26032445112124863), NULL))
        self.assertEqual(record['confidence'], '0.6597697235174577')
        self.assertEqual(record['probabilities']['critical'], '0.26032445112124863')
        failed = ge.to_record(ge.evaluate(item(state='missing'), NULL))
        self.assertIsNone(failed['confidence'])
        self.assertIsNone(failed['probabilities'])
        self.assertIsNone(failed['model_grade'])
        self.assertEqual(ge.decimal(0.0), '0.0')
        self.assertIsNone(ge.decimal(None))
        self.assertEqual(record['engine_version'], 'dart008-engine-v1')

    def test_policy_validation_and_hash(self):
        for bad in ({}, dict(NULL, version='x'), ge.candidate_policy() | {'extra': 1},
                    {**NULL, 'critical_guard': {'min_critical_probability': 1.5}},
                    {**NULL, 'correction': {'unresolved_original': 'drop'}}):
            with self.assertRaises(ValueError):
                ge.validate_policy(bad)
        self.assertNotEqual(ge.policy_sha256(NULL), ge.policy_sha256(ge.candidate_policy(0.3)))
        self.assertEqual(ge.evaluate(item(), NULL).policy_sha256, ge.policy_sha256(NULL))

    def test_policy_file_is_provisional_v2_and_pinned(self):
        raw = gr.POLICY.read_bytes()
        self.assertNotIn(b'\r\n', raw)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), gr.POLICY_FILE_SHA256)
        self.assertNotEqual(gr.POLICY_FILE_SHA256, gr.POLICY_V1_SHA256)
        policy = gr.load_policy()
        self.assertEqual(policy, {'version': 'dart008-policy-v2-provisional',
                                  'critical_guard': {'min_critical_probability': 0.30},
                                  'low_confidence': {'min_confidence': 0.60},
                                  'correction': {'unresolved_original': 'pass_through'}})
        with tempfile.TemporaryDirectory() as temp:
            other = Path(temp, 'p.json')
            other.write_bytes(json.dumps(ge.candidate_policy(0.3)).encode('utf-8'))
            with self.assertRaises(ValueError):
                gr.load_policy(other)

    def test_file_policy_boundaries(self):
        policy = gr.load_policy()
        self.assertEqual(ge.evaluate(item(confidence=0.60, critical=0.2999), policy).reasons, ())
        self.assertEqual(ge.evaluate(item(confidence=0.60, critical=0.30), policy).reasons, ('critical_guard',))
        self.assertEqual(ge.evaluate(item(confidence=0.5999, critical=0.1), policy).reasons, ('low_confidence',))
        self.assertEqual(ge.evaluate(item(confidence=0.55, critical=0.35), policy).reasons,
                         ('critical_guard', 'low_confidence'))
        self.assertEqual(ge.evaluate(item('critical', 0.7), policy).final_grade, 'critical')
        corr = ge.evaluate(item('exclude', 0.7, 0.1, correction=True), policy)
        self.assertEqual((corr.final_grade, corr.annotations), ('exclude', {'correction_unlinked': True}))
        self.assertEqual(ge.evaluate(item(state='error'), policy).final_grade, 'review')

    def test_engine_is_pure(self):
        with patch.object(builtins, 'open', side_effect=AssertionError('file')), \
                patch.object(socket, 'socket', side_effect=AssertionError('network')), \
                patch.object(sqlite3, 'connect', side_effect=AssertionError('db')), \
                patch.object(Path, 'read_bytes', side_effect=AssertionError('file')), \
                patch.object(Path, 'write_bytes', side_effect=AssertionError('file')):
            for case in (item(), item(state='error'), item(correction=True)):
                ge.to_record(ge.evaluate(case, ge.candidate_policy(0.3, 0.6, 'review')))


class ReplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.items = gr.engine_inputs()
        cls.report = gr.replay(cls.items)

    def test_answers_fixture_is_pinned(self):
        raw = gr.ANSWERS.read_bytes()
        self.assertNotIn(b'\r\n', raw)
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         'b7e0f03141e4a237fd9f4700cbcde5d1a11a01d19c4bae5be748c457357f9e4f')
        self.assertEqual(len(self.items), 54)

    def test_baseline_reproduces_007c(self):
        base = self.report['baseline']
        self.assertEqual((base['B']['agree_final'], base['B']['cases'], base['B']['review']), (20, 24, 0))
        self.assertEqual((base['C']['agree_final'], base['C']['cases'], base['C']['review']), (28, 30, 0))
        self.assertTrue(base['B']['final_equals_model'] and base['C']['final_equals_model'])
        self.assertEqual(self.report['baseline_policy_sha256'], ge.policy_sha256(NULL))
        self.assertEqual(self.report['policy_sha256'], ge.policy_sha256(gr.load_policy()))

    def test_file_policy_matches_work_recount(self):
        keys = ('review', 'review_of_correct', 'review_of_wrong', 'wrong_remaining', 'critical_misses_remaining',
                'false_alarms_remaining')
        result = self.report['policy_result']
        self.assertEqual(tuple(result['B'][k] for k in keys), (8, 5, 3, 1, 0, 0))
        self.assertEqual(tuple(result['C'][k] for k in keys), (6, 5, 1, 1, 0, 0))
        self.assertEqual(result['B'], self.report['grid']['B']['0.30|0.60'])
        only = gr.replay(self.items, candidates=False)
        self.assertNotIn('grid', only)
        self.assertEqual(only['policy_result'], result)

    def test_candidate_cells_match_hand_counts(self):
        # B wrong answers (from 007C): #10 conf .497 (model critical), #13 conf .636 crit .115,
        # #19 conf .512 (model critical), #20 conf .528 crit .341.
        r4 = self.report['r4']['B']['0.60']
        self.assertEqual((r4['review_of_wrong'], r4['wrong_remaining'], r4['false_alarms_remaining']), (3, 1, 0))
        r3 = self.report['r3']['B']
        self.assertEqual((r3['0.30']['review_of_wrong'], r3['0.35']['review_of_wrong']), (1, 0))
        for batch in ('B', 'C'):
            for table in ('r3', 'r4', 'grid'):
                for counts in self.report[table][batch].values():
                    self.assertEqual(counts['review'], counts['review_of_correct'] + counts['review_of_wrong'])
                    self.assertEqual(counts['review'] + counts['agree_final'] + counts['wrong_remaining'],
                                     counts['cases'])
        self.assertEqual(len(self.report['grid']['B']), 25)

    def test_case_and_correction_tables(self):
        self.assertEqual(len(self.report['cases']['B']), 24)
        self.assertEqual(len(self.report['cases']['C']), 30)
        self.assertEqual([c['seq'] for c in self.report['corrections']['B']], [13, 15, 20, 22])
        for row in self.report['corrections']['B'] + self.report['corrections']['C']:
            self.assertEqual(row['review']['final_grade'], 'review')
            self.assertNotEqual(row['pass_through']['final_grade'], 'review')
        first = self.report['cases']['B'][0]
        self.assertTrue(first['decided_at_utc'].endswith('Z'))
        self.assertIsInstance(first['confidence'], str)

    def test_export_with_lf_and_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            gr.export(temp, self.report)
            raw = Path(temp, 'replay.json').read_bytes()
            self.assertNotIn(b'\r\n', raw)
            self.assertEqual(Path(temp, 'SHA256SUMS.txt').read_text(encoding='ascii'),
                             f'{hashlib.sha256(raw).hexdigest()}  replay.json\n')


if __name__ == '__main__':
    unittest.main()
