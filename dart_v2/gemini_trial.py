"""Single-attempt gateway. Importing or constructing it makes no API requests."""

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .gemini_budget import Ledger, Limits, Result, pacific_day
from .gemini_contract import (FLASH, PATHS, InvalidAnswer, Response, decision_call, flash_call,
                              parse_answer, usage)


KEY_ENV = 'DART_V2_GEMINI_TEST_API_KEY'
ENDPOINTS = {model: 'https://generativelanguage.googleapis.com' + path for model, path in PATHS.items()}


@dataclass(frozen=True)
class LiveApproval:
    project: str
    confirmed_limits: dict
    free_tier_verified: bool
    billing_disabled_verified: bool
    attempts: int


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post(url, body, key):
    request = Request(url, data=body, method='POST',
                      headers={'Content-Type': 'application/json', 'x-goog-api-key': key})
    opener = build_opener(NoRedirect)
    try:
        reply = opener.open(request, timeout=20)
    except HTTPError as exc:
        reply = exc
    with reply:
        status = reply.code
        try:
            body = json.loads(reply.read())
        except (ValueError, UnicodeError):
            body = None
        return Response(status, dict(reply.headers.items()), body)


def _validated_body(call):
    """Exclude arbitrary parameters or endpoints, including on the live path."""
    try:
        body = json.loads(call.body)
        if call.model == FLASH:
            expected = flash_call(body['contents'][0]['parts'][0]['text'],
                                  max_output_tokens=body['generationConfig']['maxOutputTokens'])
        else:
            question = body['questions']['importance']
            expected = decision_call(body['input'], question['instructions'], question['criteria'])
        return call == expected
    except (IndexError, KeyError, TypeError, ValueError):
        return False


def _error_details(data):
    error = data.get('error') if isinstance(data, dict) else None
    error = error if isinstance(error, dict) else {}
    details = error.get('details')
    return error, [d for d in details if isinstance(d, dict)] if isinstance(details, list) else []


def _retry_after(response, details, now):
    hints = [0.0]
    for key, value in response.headers.items():
        if key.lower() != 'retry-after':
            continue
        if re.fullmatch(r'\d{1,12}', value):
            hints.append(float(value))
        else:
            try:
                stamp = parsedate_to_datetime(value)
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                hints.append(stamp.timestamp() - now)
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    for detail in details:
        delay = detail.get('retryDelay')
        if (detail.get('@type') == 'type.googleapis.com/google.rpc.RetryInfo' and
                isinstance(delay, str) and re.fullmatch(r'\d{1,12}(?:\.\d{1,9})?s', delay)):
            hints.append(float(delay[:-1]))
    return max(hints)


def _daily_quota(error, details):
    for detail in details:
        violations = detail.get('violations')
        if (detail.get('@type') == 'type.googleapis.com/google.rpc.QuotaFailure' and
                isinstance(violations, list)):
            for item in violations:
                if isinstance(item, dict):
                    tag = re.sub(r'[^a-z]', '', (str(item.get('quotaId', '')) +
                                                 str(item.get('quotaMetric', ''))).lower())
                    if 'perday' in tag or 'daily' in tag:
                        return True
    return bool(re.search(r'\bdaily\b|\bper[- ]day\b', str(error.get('message', '')), re.I))


def _classify(call, response, now, delay):
    status, data = response.status, response.data
    if status == 200:
        actual = usage(call.model, data)
        candidates = data.get('candidates') if call.model == FLASH and isinstance(data, dict) else None
        finish = (candidates[0].get('finishReason') if isinstance(candidates, list) and candidates and
                  isinstance(candidates[0], dict) else None)
        if finish not in ('STOP', 'MAX_TOKENS', 'SAFETY', 'RECITATION', 'LANGUAGE', 'OTHER',
                          'BLOCKLIST', 'PROHIBITED_CONTENT', 'SPII', 'MALFORMED_FUNCTION_CALL',
                          'IMAGE_SAFETY', 'UNEXPECTED_TOOL_CALL', 'TOO_MANY_TOOL_CALLS',
                          'FINISH_REASON_UNSPECIFIED'):
            finish = None
        try:
            return Result('complete', 'ok', value=parse_answer(call, data), usage=actual, finish_reason=finish), None
        except InvalidAnswer as exc:
            return Result('held', str(exc), usage=actual, finish_reason=finish), None
    error, details = _error_details(data)
    if status == 429:
        daily = _daily_quota(error, details)
        reason = 'provider_daily_quota' if daily else 'provider_rate_limit'
        until = max(now + max(60, _retry_after(response, details, now)),
                    pacific_day(now)[1] if daily else now)
        return Result('retry', reason, until), (until, reason)
    if status == 408 or 500 <= status < 600:
        return Result('retry', 'provider_transient', now + max(delay, _retry_after(response, details, now))), None
    if status == 401 or any(d.get('reason') == 'API_KEY_INVALID' for d in details):
        return Result('held', 'authentication'), None
    if status == 403:
        return Result('held', 'permission'), None
    if status == 404:
        return Result('held', 'model_or_endpoint_unavailable'), None
    if status == 400 and error.get('code') in (
            'safety', 'prohibited_content', 'blocklist', 'image_safety', 'content_blocked'):
        return Result('held', 'blocked_content'), None
    return Result('held', 'request_or_configuration'), None


class Trial:
    def __init__(self, db_path, *, project, models, shared=None, clock=time.time,
                 transport=None, max_attempts=3, live=False, approval=None):
        if (not models or not set(models) <= ENDPOINTS.keys() or not all(isinstance(v, Limits) for v in models.values()) or
                (shared is not None and not isinstance(shared, Limits))):
            raise ValueError('Provide explicit limits for supported trial models')
        if not isinstance(project, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', project):
            raise ValueError('Provide a non-secret stable project identifier')
        if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
            raise ValueError('max_attempts must be within 1–5')
        if live and transport is not None:
            raise ValueError('A live trial cannot use an injected transport')
        self.ledger = Ledger(db_path)
        self.project, self.models, self.shared = project, dict(models), shared
        self.clock, self.transport = clock, transport
        self.max_attempts = 1 if live else max_attempts
        self.live, self.approval = live, approval

    def attempt(self, operation, call):
        if not self.live and self.transport is None:
            return Result('offline', 'offline_default')
        if call.model not in self.models or not _validated_body(call):
            return Result('held', 'model_or_request_not_allowed')
        if not isinstance(operation, str) or not re.fullmatch(r'[A-Za-z0-9_:-]{1,100}', operation):
            raise ValueError('Use a non-secret operation ID')
        transport, cap, mode = self.transport, None, 'mock'
        if self.live:
            approved = self.approval
            if (not isinstance(approved, LiveApproval) or approved.project != self.project or
                    approved.free_tier_verified is not True or approved.billing_disabled_verified is not True or
                    approved.confirmed_limits != self.models or
                    type(approved.attempts) is not int or not 1 <= approved.attempts <= 2):
                return Result('held', 'live_free_project_or_limits_unverified')
            key = os.environ.get(KEY_ENV, '').strip()
            # AI Studio authorization keys can contain a dot (for example, AQ.).
            if not re.fullmatch(r'[A-Za-z0-9_.-]+', key):
                return Result('held', 'live_test_key_missing_or_invalid')
            transport, cap, mode = lambda url, body: _post(url, body, key), approved.attempts, 'live'
        admission = self.ledger.reserve(self.project, mode, operation, call, self.clock(),
                                        self.models[call.model], self.shared, self.max_attempts, cap)
        if isinstance(admission, Result):
            return admission
        attempt, number = admission
        delay = 5 * 2 ** (number - 1)
        cooldown = None
        try:
            response = transport(ENDPOINTS[call.model], call.body)
        except (URLError, OSError, HTTPException) as exc:
            timeout = isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError)
            result = Result('retry', 'timeout' if timeout else 'network_error', self.clock() + delay)
            status = None
        else:
            if isinstance(response, Response):
                status = response.status
                result, cooldown = _classify(call, response, self.clock(), delay)
            else:
                status = None
                result = Result('held', 'invalid_transport_response')
        if result.state == 'retry' and number >= self.max_attempts:
            # Preserve the failure class and any provider pause even at the cap.
            result = Result('held', result.reason, result.retry_at)
        self.ledger.finish(attempt, result, status, cooldown)
        return result
