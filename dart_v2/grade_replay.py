"""DART-008 replay: the stored DART-007C v3 answers through the grade engine (no calls, no DB).

Batch B (new 24, effect evidence) and batch C (old 30, reference) are reported separately. Candidate
policies are passed as arguments; the policy file stays null. Tables only: no threshold is chosen here.
"""

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from . import decision_compare as dc
from . import grade_engine as ge
from . import new_sample_summary as ns
from .disclosure_type import split_title
from .importance_eval import CRITERIA_SHA256, load_expected as load_old_expected


FIXTURES = Path(__file__).with_name('fixtures')
POLICY = FIXTURES / 'dart008_engine_policy.json'
POLICY_FILE_SHA256 = '1b9c368f59727eadfa279982adb59b8c20f2c54d69d91bf61c52fa52008bed4d'
# DART-008 v1 file (all thresholds null), replaced by the provisional v2 values in DART-008B.
POLICY_V1_SHA256 = '44ac2cc038de065dd2e568cec6e01fc83c5ccf1dfa9a4ef27ba98e4f3ddb072c'
ANSWERS = FIXTURES / 'dart008_007c_answers.json'
EVIDENCE_SHA256 = '1fe1e641fdf291bf9047558ee99de83eb1c21faa1bc5fc375c39c613162a4043'
R3_VALUES = (0.20, 0.25, 0.30, 0.35, 0.40)
R4_VALUES = (0.50, 0.55, 0.60, 0.65, 0.70)
REPRESENTATIVE = {'R3=0.30': (0.30, None), 'R4=0.60': (None, 0.60)}


def load_policy(path=POLICY):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != POLICY_FILE_SHA256:
        raise ValueError('policy file differs from the recorded dart008 policy')
    return ge.validate_policy(json.loads(raw.decode('utf-8')))


def write_answers(evidence, target=ANSWERS):
    """Freeze the 54 v3 answers (batches B and C) from the DART-007C evidence (hash checked)."""
    raw = Path(evidence).read_bytes()
    if hashlib.sha256(raw).hexdigest() != EVIDENCE_SHA256:
        raise ValueError('DART-007C evidence differs from the recorded file')
    calls = [c for c in json.loads(raw.decode('utf-8'))['calls'] if c['batch'] in ('B', 'C')]
    rows = [{k: c[k] for k in ('batch', 'seq', 'receipt', 'prompt_version', 'request_hash', 'state', 'started_kst',
                               'response')} for c in calls]
    content = {'note': 'DART-007C 묶음 B(새 24건 v3)·C(구 30건 v3) Decision 응답. DART-008 재현 평가 입력. 다시 호출하지 않는다.',
               'source': 'docs/evidence/dart007c/outputs.json (main)', 'source_sha256': EVIDENCE_SHA256,
               'calls': rows}
    Path(target).write_bytes((json.dumps(content, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    return rows


def load_answers(path=ANSWERS, requests=None):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    requests = dc.build_requests() if requests is None else requests
    keys = [(c['batch'], c['receipt']) for c in data['calls']]
    if data['source_sha256'] != EVIDENCE_SHA256 or keys != [k for k in requests if k[0] in ('B', 'C')]:
        raise ValueError('frozen DART-007C answers do not follow the B and C requests')
    for c in data['calls']:
        if c['request_hash'] != hashlib.sha256(requests[(c['batch'], c['receipt'])]['call'].body).hexdigest():
            raise ValueError(f"DART-007C request mismatch: {c['batch']} {c['receipt']}")
    return {(c['batch'], c['receipt']): c for c in data['calls']}


def utc(kst_text):
    return datetime.fromisoformat(kst_text).astimezone(timezone.utc).isoformat(timespec='milliseconds').replace(
        '+00:00', 'Z')


def engine_inputs(answers=None, requests=None):
    """(batch, receipt) -> (EngineInput, expected grade) for B and C."""
    requests = dc.build_requests() if requests is None else requests
    answers = load_answers(requests=requests) if answers is None else answers
    summaries = ns.load_summaries()
    groups = {'B': (dc.new_cases(), {r: i['grade'] for r, i in ns.load_expected().items()}),
              'C': (dc.old_cases(), load_old_expected())}
    items = {}
    for (batch, receipt), call in answers.items():
        cases, expected = groups[batch]
        case = cases[receipt]
        request = requests[(batch, receipt)]['call']
        try:
            parsed = dc.parse_decision(call['response'], request) if call['state'] == 'answered' else None
        except (dc.InvalidAnswer, AttributeError, TypeError, ValueError, KeyError):
            parsed = None
        decision = {'state': 'answered', **parsed} if parsed else {'state': 'invalid'}
        summary_state = summaries[receipt]['state'] if batch == 'B' else 'summarized'
        summary_sha = summaries[receipt]['output_sha256'] if batch == 'B' else hashlib.sha256(
            case['summary'].encode('utf-8')).hexdigest()
        items[(batch, receipt)] = (ge.EngineInput(
            receipt_no=receipt, company=case['case']['company'], title=case['case']['title'],
            types=tuple(case['types']), is_correction=split_title(case['case']['title'])[2],
            summary_state=summary_state, number_flags=dict(case['flags']), decision=decision,
            meta={'prompt_version': call['prompt_version'], 'criteria_sha256': CRITERIA_SHA256,
                  'rules_sha256': ns.RULES_SHA256, 'summary_sha256': summary_sha,
                  'request_sha256': call['request_hash'], 'decided_at_utc': utc(call['started_kst'])}),
            expected[receipt], case['seq'])
    return items


def cell(results):
    """Counts for one policy over [(EngineResult, expected)]."""
    out = {'cases': len(results), 'review': 0, 'review_of_correct': 0, 'review_of_wrong': 0, 'wrong_remaining': 0,
           'critical_misses_remaining': 0, 'false_alarms_remaining': 0, 'agree_final': 0}
    for result, expected in results:
        correct = result.model_grade == expected
        if result.final_grade == 'review':
            out['review'] += 1
            out['review_of_correct' if correct else 'review_of_wrong'] += 1
        else:
            out['agree_final'] += result.final_grade == expected
            out['wrong_remaining'] += result.final_grade != expected
        if expected == 'critical' and result.final_grade not in ('critical', 'review'):
            out['critical_misses_remaining'] += 1
        if expected != 'critical' and result.final_grade == 'critical':
            out['false_alarms_remaining'] += 1
    return out


def run_policy(items, batch, policy):
    return [(ge.evaluate(item, policy), expected) for (b, _), (item, expected, _) in items.items() if b == batch]


def replay(items=None, policy=None, candidates=True):
    """Baseline (explicit null policy), the given policy (default: the policy file) and, if asked, candidates."""
    items = engine_inputs() if items is None else items
    policy = load_policy() if policy is None else policy
    null = ge.candidate_policy()
    report = {'engine_version': ge.ENGINE_VERSION, 'policy': policy, 'policy_sha256': ge.policy_sha256(policy),
              'baseline_policy_sha256': ge.policy_sha256(null), 'baseline': {}, 'policy_result': {},
              'cases': {}, 'corrections': {}}
    if candidates:
        report.update(r3={}, r4={}, grid={})
    for batch in ('B', 'C'):
        base = run_policy(items, batch, null)
        report['baseline'][batch] = cell(base) | {
            'final_equals_model': all(r.final_grade == r.model_grade for r, _ in base)}
        report['policy_result'][batch] = cell(run_policy(items, batch, policy))
        if candidates:
            report['r3'][batch] = {f'{v:.2f}': cell(run_policy(items, batch, ge.candidate_policy(v, None)))
                                   for v in R3_VALUES}
            report['r4'][batch] = {f'{v:.2f}': cell(run_policy(items, batch, ge.candidate_policy(None, v)))
                                   for v in R4_VALUES}
            report['grid'][batch] = {f'{a:.2f}|{b:.2f}': cell(run_policy(items, batch, ge.candidate_policy(a, b)))
                                     for a in R3_VALUES for b in R4_VALUES}
        rows = []
        for (b, receipt), (item, expected, seq) in items.items():
            if b != batch:
                continue
            base_result = ge.evaluate(item, null)
            applied = ge.evaluate(item, policy)
            row = {'seq': seq, 'receipt': receipt, 'company': item.company, 'expected': expected,
                   'model_grade': base_result.model_grade, 'confidence': ge.decimal(base_result.confidence),
                   'critical_probability': ge.decimal(base_result.probabilities and
                                                      base_result.probabilities['critical']),
                   'is_correction': item.is_correction, 'number_flags': item.number_flags,
                   'decided_at_utc': item.meta['decided_at_utc'],
                   'policy': {'final_grade': applied.final_grade, 'reasons': list(applied.reasons),
                              'annotations': applied.annotations}}
            if candidates:
                for label, (a, c) in REPRESENTATIVE.items():
                    r = ge.evaluate(item, ge.candidate_policy(a, c))
                    row[label] = {'final_grade': r.final_grade, 'reasons': list(r.reasons)}
            rows.append(row)
        report['cases'][batch] = rows
        if candidates:
            report['corrections'][batch] = [
                {'seq': seq, 'receipt': receipt, 'company': item.company, 'expected': expected,
                 **{mode: {'final_grade': (r := ge.evaluate(item, ge.candidate_policy(correction=mode))).final_grade,
                           'reasons': list(r.reasons), 'annotations': r.annotations}
                    for mode in ge.CORRECTION_MODES}}
                for (b, receipt), (item, expected, seq) in items.items() if b == batch and item.is_correction]
    return report


def export(folder, report=None):
    report = replay() if report is None else report
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    content = {'meta': {'evidence': 'docs/evidence/dart007c/outputs.json', 'evidence_sha256': EVIDENCE_SHA256,
                        'answers_fixture_sha256': hashlib.sha256(ANSWERS.read_bytes()).hexdigest(),
                        'policy_file_sha256': POLICY_FILE_SHA256, 'ai_calls': 0}, 'replay': report}
    target = folder / 'replay.json'
    target.write_bytes((json.dumps(content, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    (folder / 'SHA256SUMS.txt').write_bytes(
        f'{hashlib.sha256(target.read_bytes()).hexdigest()}  replay.json\n'.encode('ascii'))
    return content


def main():
    parser = argparse.ArgumentParser(description='DART-008 grade engine replay (no calls)')
    parser.add_argument('--folder', type=Path, required=True)
    parser.add_argument('--policy-only', action='store_true', help='Policy file and null baseline only (no candidate tables)')
    args = parser.parse_args()
    export(args.folder, replay(candidates=not args.policy_only))
    print('exported')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
