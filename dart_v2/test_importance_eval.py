import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .gemini_contract import DECISION
from .importance_eval import (CHOICES, GRADES, INSTRUCTIONS, PROMPT_VERSION, decision_request, evaluate,
                              load_expected, load_inputs, load_review_rule, load_summaries)


def mock_decision(choice, confidence=0.9, top=0.8, output_tokens=0):
    rest = round((1 - top) / 2, 6)
    probabilities = {grade: (top if grade == choice else rest) for grade in GRADES}
    probabilities[[g for g in GRADES if g != choice][0]] = round(1 - top - rest, 6)
    return {'answers': {'importance': {'type': 'choice', 'choice': choice, 'confidence': confidence,
                                       'probabilities': probabilities}},
            'usage': {'total_input_tokens': 300, 'total_output_tokens': output_tokens, 'total_tokens': 300}}


UNSET = {'min_confidence': None, 'min_top_probability': None}


class ImportanceEvaluationTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No network in preparation')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))
        self.summaries = load_summaries()
        self.all_expected = load_expected()
        # The 8 summarized cases are scored here; the 22 added candidates have no summary until DART-006B1.
        self.expected = {r: g for r, g in self.all_expected.items() if r in self.summaries}
        self.requests = {r: decision_request(s['case'], s['summary']) for r, s in self.summaries.items()}

    def labeled(self):
        return {r: g for r, g in self.expected.items() if g is not None}

    def test_fixtures_hold_confirmed_grades_for_all_thirty_cases(self):
        self.assertEqual(len(self.summaries), 8)
        self.assertEqual(len(self.all_expected), 30)
        grades = list(self.all_expected.values())
        self.assertNotIn(None, grades)
        self.assertEqual((grades.count('critical'), grades.count('normal'), grades.count('exclude')), (6, 20, 4))
        self.assertEqual(set(self.labeled()), set(self.summaries))
        self.assertEqual(sorted(self.labeled().values()).count('critical'), 2)
        self.assertEqual(sorted(self.labeled().values()).count('exclude'), 1)
        added = {r: g for r, g in self.all_expected.items() if r not in self.summaries}
        self.assertEqual(set(added), set(load_inputs()))
        self.assertEqual({g: list(added.values()).count(g) for g in GRADES},
                         {'critical': 4, 'normal': 15, 'exclude': 3})
        self.assertEqual(load_review_rule(), UNSET)

    def test_request_uses_summary_and_verified_numbers_without_answer_key(self):
        expected_text = Path(__file__).with_name('fixtures').joinpath('dart006_expected.json').read_text(
            encoding='utf-8')
        for receipt, call in self.requests.items():
            body = json.loads(call.body)
            self.assertEqual(call.model, DECISION)
            question = body['questions']['importance']
            self.assertEqual(question['criteria'], CHOICES)
            self.assertEqual(question['instructions'], INSTRUCTIONS)
            self.assertIn(self.summaries[receipt]['summary'].strip(), body['input'])
            self.assertIn('[Python 검증 수치]', body['input'])
            raw = call.body.decode('utf-8')
            for marker in ('expected', 'confirmed', '확정 등급', '제안 등급', receipt):
                self.assertNotIn(marker, raw)
            self.assertNotIn(expected_text, raw)
        sk = json.loads(self.requests['20260807800602'].body)['input']
        self.assertIn('- amount: 19100000000000 KRW', sk)
        lg = json.loads(self.requests['20260824800215'].body)['input']
        self.assertIn('- 없음', lg)

    def test_instructions_and_choices_hold_no_case_specific_expressions(self):
        self.assertEqual(PROMPT_VERSION, 'dart006-decision-v2')
        shared = INSTRUCTIONS + ''.join(CHOICES.values())
        markers = {'절사', '오기', '서식', '수량', '한도', '시공사', '물적분할', '재해명', 'M17', 'HCN', 'LTE-R'}
        for summary in self.summaries.values():
            case = summary['case']
            markers.add(case['company'])
            for fact in case['facts']:
                if fact['kind'] == 'number':
                    markers.add(fact['expected'])
        for marker in markers:
            self.assertNotIn(marker, shared, marker)

    def test_perfect_agreement(self):
        responses = {r: mock_decision(g) for r, g in self.labeled().items()}
        report = evaluate(self.requests, responses, self.expected, UNSET)
        self.assertEqual((report['scored'], report['agreed'], report['agreement']), (8, 8, 1.0))
        self.assertEqual(report['review_rule'], 'unset')
        self.assertEqual(report['unlabeled'], [])
        self.assertEqual((report['critical_misses'], report['false_alarms'], report['critical_excluded']), ([], [], []))
        self.assertEqual(report['confusion']['normal']['normal'], 5)
        full = evaluate(self.requests, responses, self.all_expected, UNSET)
        self.assertEqual(full['scored'], 8)
        self.assertEqual(set(full['missing']), set(load_inputs()))
        self.assertEqual(full['excluded_by_grade']['critical']['missing'], 4)

    def test_misses_and_false_alarms_are_counted_separately_without_weights(self):
        responses = {r: mock_decision(g) for r, g in self.labeled().items()}
        responses['20260807800602'] = mock_decision('normal')       # critical -> normal
        responses['20260617000504'] = mock_decision('critical')     # exclude -> critical
        responses['20260609900839'] = mock_decision('critical')     # normal -> critical
        responses['20260617000461'] = mock_decision('exclude')      # normal -> exclude
        report = evaluate(self.requests, responses, self.expected, UNSET)
        self.assertEqual((report['scored'], report['agreed'], report['agreement']), (8, 4, 0.5))
        self.assertEqual(report['critical_misses'], [{'receipt': '20260807800602', 'choice': 'normal'}])
        self.assertEqual(report['false_alarms'], [{'receipt': '20260609900839', 'expected': 'normal'},
                                                  {'receipt': '20260617000504', 'expected': 'exclude'}])
        self.assertEqual(report['confusion']['critical'], {'exclude': 0, 'normal': 1, 'critical': 1})
        self.assertEqual(report['confusion']['normal']['exclude'], 1)
        self.assertEqual(sum(sum(row.values()) for row in report['confusion'].values()), 8)

    def test_invalid_and_missing_responses_are_not_scored(self):
        responses = {r: mock_decision(g) for r, g in self.labeled().items()}
        responses['20260807800602'] = mock_decision('critical', output_tokens=5)
        responses['20260527800625'] = {'answers': {'importance': {'type': 'choice', 'choice': 'urgent'}}}
        del responses['20261130800288']
        responses['20261123000383'] = 'not json object'
        report = evaluate(self.requests, responses, self.expected, UNSET)
        self.assertEqual(report['missing'], ['20261130800288'])
        self.assertEqual({i['receipt'] for i in report['invalid']},
                         {'20260807800602', '20260527800625', '20261123000383'})
        self.assertEqual(report['scored'], 4)
        self.assertEqual(report['critical_misses'], [])
        self.assertEqual(report['critical_excluded'], [{'receipt': '20260527800625', 'reason': 'invalid'},
                                                       {'receipt': '20260807800602', 'reason': 'invalid'}])
        self.assertEqual(report['excluded_by_grade'], {
            'exclude': {'missing': 0, 'invalid': 0, 'review': 0},
            'normal': {'missing': 1, 'invalid': 1, 'review': 0},
            'critical': {'missing': 0, 'invalid': 2, 'review': 0}})

    def test_review_rule_is_external_and_applies_only_when_set(self):
        responses = {r: mock_decision(g, confidence=0.4, top=0.5) for r, g in self.labeled().items()}
        unset = evaluate(self.requests, responses, self.expected, UNSET)
        self.assertEqual((unset['review'], unset['scored']), ([], 8))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, 'rule.json')
            path.write_text(json.dumps({'min_confidence': 0.6, 'min_top_probability': None}), encoding='utf-8')
            rule = load_review_rule(path)
            report = evaluate(self.requests, responses, self.expected, rule)
            self.assertEqual(report['scored'], 0)
            self.assertIsNone(report['agreement'])
            self.assertEqual(len(report['review']), 8)
            self.assertEqual(report['review'][0]['reasons'], ['low_confidence'])
            self.assertEqual(report['excluded_by_grade']['critical']['review'], 2)
            self.assertEqual({i['reason'] for i in report['critical_excluded']}, {'review'})
            path.write_text(json.dumps({'min_confidence': 1.5, 'min_top_probability': None}), encoding='utf-8')
            with self.assertRaises(ValueError):
                load_review_rule(path)

    def test_tampered_summary_or_grade_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            source = json.loads(Path(__file__).with_name('fixtures').joinpath(
                'dart006_summaries.json').read_text(encoding='utf-8'))
            source['summaries'][0]['output'] += ' 추가'
            path = Path(folder, 'summaries.json')
            path.write_text(json.dumps(source, ensure_ascii=False), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'output hash mismatch'):
                load_summaries(path)
            grades = Path(folder, 'expected.json')
            grades.write_text(json.dumps({'expected': {'1': {'grade': 'high'}}}), encoding='utf-8')
            with self.assertRaises(ValueError):
                load_expected(grades)


class FixedInputsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No network in preparation')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))
        self.path = Path(__file__).with_name('fixtures') / 'dart006_inputs.json'
        self.inputs = load_inputs()

    def test_added_candidates_are_fixed_with_sources_and_no_grades(self):
        added = set(load_expected()) - set(load_summaries())
        self.assertEqual(set(self.inputs), added)
        self.assertEqual(len(self.inputs), 22)
        for receipt, case in self.inputs.items():
            self.assertTrue(case['input'].strip())
            if len(case['sources']) > 1 or case['input'].startswith('['):
                self.assertTrue(all(len(line) <= 1000 for line in case['input'].splitlines()), receipt)
            for key in ('grade', 'expected', 'suggested', 'v1', 'decision'):
                self.assertNotIn(key, case)
        self.assertIn('정정후', self.inputs['20261203800503']['input'].replace(' ', ''))
        self.assertIn('(추후 확정)', self.inputs['20261111000261']['input'])
        self.assertEqual([o['chars'] for o in self.inputs['20261006000329']['omitted']], [2507, 2093, 1041])

    def test_tampered_input_or_source_is_rejected(self):
        source = json.loads(self.path.read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, 'inputs.json')
            for change, message in ((lambda c: c.update(input=c['input'] + ' '), 'input hash'),
                                    (lambda c: c.update(viewer=c['viewer'][:-1] + '0'), 'receipt'),
                                    (lambda c: c['sources'][0].update(read_at_kst=''), 'source')):
                data = json.loads(json.dumps(source))
                change(data['cases'][0])
                path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, message):
                    load_inputs(path)


if __name__ == '__main__':
    unittest.main()
