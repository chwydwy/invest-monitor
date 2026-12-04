"""Text-only contracts for the isolated Gemini trial."""

import json
import math
import re
from dataclasses import dataclass


FLASH = 'gemini-3.5-flash-lite'
DECISION = 'gemini-decision-1'
PATHS = {FLASH: f'/v1beta/models/{FLASH}:generateContent', DECISION: '/v1beta/decisions'}


@dataclass(frozen=True)
class Call:
    model: str
    body: bytes

    @property
    def estimated_input(self):
        # Text-only planning estimate, not an official tokenizer or guarantee.
        return len(self.body) + 256


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict
    data: object


class InvalidAnswer(ValueError):
    pass


def encode(model, body):
    return Call(model, json.dumps(body, ensure_ascii=False, separators=(',', ':'),
                                  sort_keys=True).encode('utf-8'))


def flash_call(prompt, *, max_output_tokens):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('Flash-Lite prompt is required')
    if type(max_output_tokens) is not int or max_output_tokens <= 0:
        raise ValueError('Positive max_output_tokens is required')
    return encode(FLASH, {'contents': [{'role': 'user', 'parts': [{'text': prompt}]}],
                          'generationConfig': {'maxOutputTokens': max_output_tokens}})


def decision_call(text, instructions, choices):
    if any(not isinstance(s, str) or not s.strip() for s in (text, instructions)):
        raise ValueError('Decision input and instructions are required')
    if (not isinstance(choices, dict) or not 2 <= len(choices) <= 255 or
            any(not isinstance(k, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', k) or
                not isinstance(v, str) for k, v in choices.items())):
        raise ValueError('Decision requires 2–255 labeled choices')
    return encode(DECISION, {'model': DECISION, 'input': text, 'questions': {
        'importance': {'type': 'choice', 'instructions': instructions, 'criteria': choices}}})


def usage(model, data):
    if not isinstance(data, dict):
        return {}
    if model == FLASH:
        raw = data.get('usageMetadata')
        fields = {'input': 'promptTokenCount', 'output': 'candidatesTokenCount',
                  'thinking': 'thoughtsTokenCount', 'total': 'totalTokenCount'}
    else:
        raw = data.get('usage')
        fields = {'input': 'total_input_tokens', 'output': 'total_output_tokens', 'total': 'total_tokens'}
    return {label: raw[key] for label, key in fields.items()
            if isinstance(raw, dict) and type(raw.get(key)) is int and raw[key] >= 0}


def parse_flash(data):
    candidates = data.get('candidates')
    feedback = data.get('promptFeedback')
    if isinstance(feedback, dict) and feedback.get('blockReason') not in (None, '', 'BLOCK_REASON_UNSPECIFIED'):
        raise InvalidAnswer('blocked_content')
    if (not isinstance(candidates, list) or len(candidates) != 1 or
            not isinstance(candidates[0], dict)):
        raise InvalidAnswer('missing_candidate')
    candidate = candidates[0]
    finish = candidate.get('finishReason')
    if finish == 'MAX_TOKENS':
        raise InvalidAnswer('truncated_answer')
    if finish != 'STOP':
        raise InvalidAnswer('unfinished_answer')
    content = candidate.get('content')
    parts = content.get('parts') if isinstance(content, dict) else None
    texts = []
    if not isinstance(parts, list):
        raise InvalidAnswer('missing_text')
    for part in parts:
        if not isinstance(part, dict) or not isinstance(part.get('text'), str):
            raise InvalidAnswer('invalid_text_part')
        if not part.get('thought'):
            texts.append(part['text'])
    text = ''.join(texts).strip()
    if not text:
        raise InvalidAnswer('missing_text')
    return text


def probability(value):
    return type(value) in (int, float) and 0 <= value <= 1


def parse_decision(data, call):
    answers = data.get('answers')
    answer = answers.get('importance') if isinstance(answers, dict) else None
    if not isinstance(answer, dict) or answer.get('type') != 'choice':
        raise InvalidAnswer('missing_choice')
    options = json.loads(call.body)['questions']['importance']['criteria']
    choice, probabilities = answer.get('choice'), answer.get('probabilities')
    confidence = answer.get('confidence')
    if (not isinstance(choice, str) or choice not in options or not probability(confidence) or
            not isinstance(probabilities, dict) or probabilities.keys() != options.keys() or
            not all(map(probability, probabilities.values())) or
            not math.isclose(sum(probabilities.values()), 1, abs_tol=0.001) or
            probabilities[choice] < max(probabilities.values()) or usage(DECISION, data).get('output', 0) != 0):
        raise InvalidAnswer('invalid_choice')
    return {'choice': choice, 'confidence': confidence, 'probabilities': probabilities}


def parse_answer(call, data):
    if not isinstance(data, dict):
        raise InvalidAnswer('invalid_response')
    return parse_flash(data) if call.model == FLASH else parse_decision(data, call)
