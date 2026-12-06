"""DART-008: final grade engine (pure functions; no files, network, database or AI calls).

Rules, in this order:
  R1 (fixed)    summary not 'summarized' or decision not 'answered' (or not a valid answer) -> review,
                reason ai_unavailable, no model grade. An AI failure never becomes 'exclude'.
  R2 (fixed)    otherwise the final grade starts as the model grade.
  R3 (setting)  critical_guard.min_critical_probability: model grade is not critical and
                P(critical) >= value -> reason critical_guard.
  R4 (setting)  low_confidence.min_confidence: confidence < value -> reason low_confidence.
  R5 (setting)  correction.unresolved_original: 'pass_through' keeps the model grade of a correction and
                adds the annotation correction_unlinked; 'review' sends every correction to review with the
                reason correction_unresolved.
  Number-trace flags never change the grade; they are annotations only.
  Any reason -> final grade review; every reason is listed. A null setting is inactive.
"""

import hashlib
import json
import math
from dataclasses import dataclass, field


ENGINE_VERSION = 'dart008-engine-v1'
POLICY_VERSION = 'dart008-policy-v1'
# Accepted policy file versions; the rules do not depend on the version (DART-008B adds the provisional v2,
# DART-009C the provisional v3).
POLICY_VERSIONS = (POLICY_VERSION, 'dart008-policy-v2-provisional', 'dart008-policy-v3-provisional')
GRADES = ('exclude', 'normal', 'critical')
FINAL_GRADES = GRADES + ('review',)
SUMMARY_STATES = ('summarized', 'held', 'missing')
DECISION_STATES = ('answered', 'invalid', 'missing', 'error')
CORRECTION_MODES = ('pass_through', 'review')
NULL_POLICY = {'version': POLICY_VERSION, 'critical_guard': {'min_critical_probability': None},
               'low_confidence': {'min_confidence': None}, 'correction': {'unresolved_original': 'pass_through'}}


@dataclass(frozen=True)
class EngineInput:
    receipt_no: str
    company: str
    title: str
    types: tuple
    is_correction: bool
    summary_state: str
    number_flags: dict = field(default_factory=dict)
    decision: dict = field(default_factory=dict)  # state, choice, confidence, probabilities
    meta: dict = field(default_factory=dict)      # prompt_version, criteria/rules/summary/request hashes


@dataclass(frozen=True)
class EngineResult:
    receipt_no: str
    final_grade: str
    model_grade: str | None
    reasons: tuple
    annotations: dict
    confidence: float | None
    probabilities: dict | None
    policy_sha256: str
    engine_version: str = ENGINE_VERSION
    meta: dict = field(default_factory=dict)


def _threshold(value, name):
    if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1):
        raise ValueError(f'invalid policy value: {name}')
    return value


def validate_policy(policy):
    """Check the policy shape; return it unchanged."""
    try:
        ok = (policy['version'] in POLICY_VERSIONS and
              set(policy) == {'version', 'critical_guard', 'low_confidence', 'correction'} and
              set(policy['critical_guard']) == {'min_critical_probability'} and
              set(policy['low_confidence']) == {'min_confidence'} and
              set(policy['correction']) == {'unresolved_original'} and
              policy['correction']['unresolved_original'] in CORRECTION_MODES)
    except (KeyError, TypeError):
        ok = False
    if not ok:
        raise ValueError('policy does not match a dart008 policy version')
    _threshold(policy['critical_guard']['min_critical_probability'], 'min_critical_probability')
    _threshold(policy['low_confidence']['min_confidence'], 'min_confidence')
    return policy


def policy_sha256(policy):
    """Hash of the canonical policy JSON (sorted keys, no spaces); candidate policies get their own hash."""
    text = json.dumps(validate_policy(policy), sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def candidate_policy(min_critical_probability=None, min_confidence=None, correction='pass_through'):
    return validate_policy({'version': POLICY_VERSION,
                            'critical_guard': {'min_critical_probability': min_critical_probability},
                            'low_confidence': {'min_confidence': min_confidence},
                            'correction': {'unresolved_original': correction}})


def _probability(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1


def valid_answer(decision):
    """A stored 'answered' decision is used only when its choice, confidence and probabilities are sound."""
    probabilities = decision.get('probabilities')
    return (decision.get('state') == 'answered' and decision.get('choice') in GRADES and
            _probability(decision.get('confidence')) and isinstance(probabilities, dict) and
            set(probabilities) == set(GRADES) and all(map(_probability, probabilities.values())))


def evaluate(item, policy):
    """Final grade of one disclosure under a policy."""
    if not isinstance(item, EngineInput):
        raise TypeError('EngineInput required')
    if item.summary_state not in SUMMARY_STATES or item.decision.get('state') not in DECISION_STATES:
        raise ValueError('unknown summary or decision state')
    digest = policy_sha256(policy)
    annotations = {}
    flags = {k: v for k, v in sorted(item.number_flags.items()) if v}
    if flags:
        annotations['number_flags'] = flags
    mode = policy['correction']['unresolved_original']
    if item.is_correction and mode == 'pass_through':
        annotations['correction_unlinked'] = True
    common = dict(receipt_no=item.receipt_no, annotations=annotations, policy_sha256=digest, meta=dict(item.meta))
    # R1
    if item.summary_state != 'summarized' or not valid_answer(item.decision):
        return EngineResult(final_grade='review', model_grade=None, reasons=('ai_unavailable',),
                            confidence=None, probabilities=None, **common)
    # R2
    model = item.decision['choice']
    confidence = item.decision['confidence']
    probabilities = dict(item.decision['probabilities'])
    reasons = []
    # R3
    guard = policy['critical_guard']['min_critical_probability']
    if guard is not None and model != 'critical' and probabilities['critical'] >= guard:
        reasons.append('critical_guard')
    # R4
    floor = policy['low_confidence']['min_confidence']
    if floor is not None and confidence < floor:
        reasons.append('low_confidence')
    # R5
    if item.is_correction and mode == 'review':
        reasons.append('correction_unresolved')
    return EngineResult(final_grade='review' if reasons else model, model_grade=model, reasons=tuple(reasons),
                        confidence=confidence, probabilities=probabilities, **common)


def decimal(value):
    """Exact shortest decimal text of a float (no rounding); None stays None and differs from '0'."""
    if value is None:
        return None
    return repr(float(value))


def to_record(result):
    """Export form: probabilities and confidence as decimal strings, unknown values as null."""
    return {'receipt_no': result.receipt_no, 'final_grade': result.final_grade, 'model_grade': result.model_grade,
            'reasons': list(result.reasons), 'annotations': result.annotations,
            'confidence': decimal(result.confidence),
            'probabilities': None if result.probabilities is None else
            {g: decimal(result.probabilities[g]) for g in GRADES},
            'policy_sha256': result.policy_sha256, 'engine_version': result.engine_version, 'meta': result.meta}
