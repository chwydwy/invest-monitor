import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from email.utils import format_datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from .gemini_budget import Limits, pacific_day
from .gemini_contract import Call, DECISION, FLASH, Response, decision_call, flash_call
from .gemini_trial import ENDPOINTS, KEY_ENV, LiveApproval, NoRedirect, Trial, _post


FLASH_CALL = flash_call('공개 시험용 문장을 요약하세요.', max_output_tokens=64)
DECISION_CALL = decision_call('가상 계약이 확정됐다.', '어느 선택지에 해당합니까?',
                              {'high': '결정 사실', 'normal': '기타'})


def flash_response():
    return Response(200, {}, {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [
        {'text': '내부 추론', 'thought': True}, {'text': '가상 요약입니다.'}]}}],
        'usageMetadata': {'promptTokenCount': 18, 'candidatesTokenCount': 7,
                          'thoughtsTokenCount': 27, 'totalTokenCount': 52}})


def decision_response():
    return Response(200, {}, {'answers': {'importance': {'type': 'choice', 'choice': 'high',
        'confidence': 0.87, 'probabilities': {'high': 0.9, 'normal': 0.1}}},
        'usage': {'total_input_tokens': 34, 'total_output_tokens': 0, 'total_tokens': 34}})


class GeminiTrialTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        from . import replay
        self.enterContext(patch.object(replay, 'gettempdir', return_value=str(self.base)))
        self.db = self.base / 'invest-monitor-dart-v2' / 'gemini.sqlite3'
        self.now = datetime(2026, 12, 5, 7, 59, 59, tzinfo=timezone.utc).timestamp()
        self.calls = []
        self.limits = {FLASH: Limits(10, 50_000, 10), DECISION: Limits(10, 50_000, 10)}
        self.enterContext(patch.dict(os.environ, {KEY_ENV: ''}))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets in Gemini tests')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No real HTTP')))

    def answer(self, url, body):
        self.calls.append((url, json.loads(body)))
        return flash_response() if url == ENDPOINTS[FLASH] else decision_response()

    def trial(self, *, models=None, transport='fake', **kwargs):
        return Trial(self.db, project='test-project', models=models or self.limits, clock=lambda: self.now,
                     transport=self.answer if transport == 'fake' else transport, **kwargs)

    def test_default_no_key_reads_and_no_db_write(self):
        with patch('dart_v2.gemini_trial.os.environ.get', side_effect=AssertionError('Read key')):
            result = self.trial(transport=None).attempt('offline', FLASH_CALL)
        self.assertEqual((result.state, result.reason), ('offline', 'offline_default'))
        self.assertFalse(self.db.exists())

    def test_distinct_wire_contracts_and_reserve_before_transport(self):
        def reserved_first(url, body):
            self.assertEqual(trial.ledger.history()[-1]['state'], 'reserved')
            return self.answer(url, body)
        trial = self.trial(transport=reserved_first)
        flash = trial.attempt('flash', FLASH_CALL)
        decision = trial.attempt('decision', DECISION_CALL)
        self.assertEqual((flash.value, decision.value['choice']), ('가상 요약입니다.', 'high'))
        self.assertEqual(self.calls[0][0], ENDPOINTS[FLASH])
        self.assertEqual(self.calls[0][1]['generationConfig'], {'maxOutputTokens': 64})
        self.assertEqual(self.calls[1][0], 'https://generativelanguage.googleapis.com/v1beta/decisions')
        self.assertEqual(self.calls[1][1]['model'], DECISION)
        self.assertEqual(self.calls[1][1]['questions']['importance']['type'], 'choice')
        flash_row, decision_row = trial.ledger.history()
        self.assertGreater(flash_row['estimated_input'], flash_row['actual_input'])
        self.assertEqual((flash_row['actual_input'], flash_row['actual_output'], flash_row['actual_thinking']),
                         (18, 7, 27))
        self.assertEqual((decision_row['actual_input'], decision_row['actual_output']), (34, 0))
        self.assertNotIn('공개', str(trial.ledger.history()))

    def test_missing_truncated_and_invalid_responses_are_held(self):
        cases = [
            (FLASH_CALL, None, 'invalid_response'),
            (FLASH_CALL, {'promptFeedback': {'blockReason': 'SAFETY'}}, 'blocked_content'),
            (FLASH_CALL, {'candidates': [{'finishReason': 'MAX_TOKENS'}]}, 'truncated_answer'),
            (FLASH_CALL, {'candidates': [{'content': {'parts': [{'text': 'partial'}]}}]}, 'unfinished_answer'),
            (FLASH_CALL, {'candidates': [{'finishReason': 'STOP', 'content':
                                        {'parts': [{'text': 'thought', 'thought': True}]}}]}, 'missing_text'),
            (DECISION_CALL, {'answers': {}}, 'missing_choice'),
            (DECISION_CALL, {'answers': {'importance': {'type': 'noul'}}}, 'missing_choice'),
        ]
        for number, (call, payload, reason) in enumerate(cases):
            with self.subTest(reason=reason):
                result = self.trial(transport=lambda *_: Response(200, {}, payload)).attempt(f'bad-{number}', call)
                self.assertEqual((result.state, result.reason, result.value), ('held', reason, None))
        for field, value in [('choice', ['unknown']), ('confidence', True),
                             ('probabilities', {'normal': 0.2})]:
            with self.subTest(field=field):
                reply = decision_response()
                reply.data['answers']['importance'][field] = value
                trial = self.trial(transport=lambda *_: reply)
                self.assertEqual(trial.attempt('bad-' + field, DECISION_CALL).reason, 'invalid_choice')

    def test_model_rpm_tpm_and_exact_expiry(self):
        estimate = len(FLASH_CALL.body) + 256
        limits = {FLASH: Limits(2, 2 * estimate, 20), DECISION: self.limits[DECISION]}
        trial = self.trial(models=limits)
        start = self.now
        self.assertEqual(trial.attempt('f0', FLASH_CALL).state, 'complete')
        self.now += 2
        self.assertEqual(trial.attempt('f1', FLASH_CALL).state, 'complete')
        result = trial.attempt('f2', FLASH_CALL)
        self.assertEqual((result.reason, result.retry_at), ('model_rpm_or_tpm', start + 60))
        self.assertEqual(trial.attempt('d0', DECISION_CALL).state, 'complete')
        self.now = start + 60
        self.assertEqual(trial.attempt('f2', FLASH_CALL).state, 'complete')

    def test_input_tpm_uses_higher_observed_count_and_excludes_output(self):
        estimated = len(FLASH_CALL.body) + 256
        limits = {FLASH: Limits(5, 2 * estimated, 20)}
        reply = flash_response()
        reply.data['usageMetadata'].update(promptTokenCount=estimated + 1, candidatesTokenCount=10_000)
        trial = self.trial(models=limits, transport=lambda *_: reply)
        self.assertEqual(trial.attempt('one', FLASH_CALL).state, 'complete')
        self.assertEqual(trial.attempt('two', FLASH_CALL).reason, 'model_rpm_or_tpm')
        smaller = self.trial(models={FLASH: Limits(5, estimated - 1, 20)})
        self.assertEqual(smaller.attempt('too-big', FLASH_CALL).reason, 'model_input_exceeds_tpm')
        self.assertEqual(len(trial.ledger.history()), 1)
        self.now += 60
        reply.data['usageMetadata']['promptTokenCount'] = 1
        self.assertEqual(trial.attempt('two', FLASH_CALL).state, 'complete')
        self.assertEqual(trial.attempt('three', FLASH_CALL).state, 'complete')

    def test_shared_project_rpd_across_models_and_pacific_boundary(self):
        trial = self.trial(shared=Limits(10, 50_000, 2))
        trial.attempt('f0', FLASH_CALL)
        trial.attempt('d0', DECISION_CALL)
        blocked = self.trial(shared=Limits(10, 50_000, 2)).attempt('d1', DECISION_CALL)
        self.assertEqual((blocked.reason, blocked.retry_at), ('project_rpd', self.now + 1))
        self.now += 1
        self.assertEqual(trial.attempt('d1', DECISION_CALL).state, 'complete')
        self.assertEqual([x['pacific_day'] for x in trial.ledger.history()],
                         ['2026-12-04', '2026-12-04', '2026-12-05'])
        summer = datetime(2026, 7, 1, 6, 59, 59, tzinfo=timezone.utc).timestamp()
        self.assertEqual(pacific_day(summer), ('2026-06-30', summer + 1))

    def test_shared_project_rolling_window(self):
        trial = self.trial(shared=Limits(1, 50_000, 8))
        trial.attempt('one', FLASH_CALL)
        blocked = trial.attempt('two', DECISION_CALL)
        self.assertEqual((blocked.reason, blocked.retry_at), ('project_rpm_or_tpm', self.now + 60))
        self.now += 60
        self.assertEqual(trial.attempt('two', DECISION_CALL).state, 'complete')

    def test_counter_survives_new_process(self):
        trial = self.trial(models={FLASH: Limits(10, 50_000, 1)})
        trial.attempt('one', FLASH_CALL)
        child = '''
import json, os, sys
from pathlib import Path
sys.addaudithook(lambda event, args:
    (_ for _ in ()).throw(AssertionError('socket attempted')) if event.startswith('socket.') else None)
sys.path.insert(0, os.getcwd())
from dart_v2.gemini_budget import Limits
from dart_v2.gemini_contract import FLASH, flash_call
from dart_v2.gemini_trial import Trial
def forbidden(*args):
    raise AssertionError('transport attempted despite exhausted quota')
trial = Trial(Path(sys.argv[1]), project='test-project', models={FLASH: Limits(10, 50000, 1)},
              transport=forbidden, clock=lambda: float(sys.argv[2]))
result = trial.attempt('two', flash_call('second', max_output_tokens=64))
print(json.dumps([result.state, result.reason, result.retry_at, len(trial.ledger.history())]))
'''
        env = dict(os.environ, TMP=str(self.base), TEMP=str(self.base), TMPDIR=str(self.base))
        result = subprocess.run([sys.executable, '-I', '-X', 'utf8', '-B', '-c', child, str(self.db), str(self.now)],
                                cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True,
                                text=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ['wait', 'model_rpd', self.now + 1, 1])

    def test_timeout_and_5xx_retries_consume_attempts_and_stop(self):
        def timeout(*_):
            raise TimeoutError('secret-looking provider detail is not stored')
        trial = self.trial(transport=timeout)
        first = trial.attempt('retry', FLASH_CALL)
        self.assertEqual((first.reason, first.retry_at), ('timeout', self.now + 5))
        self.assertEqual(trial.attempt('retry', FLASH_CALL).state, 'wait')
        self.now += 5
        unavailable = self.trial(transport=lambda *_: Response(503, {}, {}))
        self.assertEqual(unavailable.attempt('retry', FLASH_CALL).reason, 'provider_transient')
        self.now += 10
        self.assertEqual(unavailable.attempt('retry', FLASH_CALL).state, 'held')
        self.assertEqual(trial.attempt('retry', FLASH_CALL).state, 'held')
        self.assertEqual(len(trial.ledger.history()), 3)
        self.assertNotIn('secret-looking', str(trial.ledger.history()))
        self.assertIsNone(trial.ledger.history()[0]['actual_input'])

    def test_rate_limit_hints_survive_restart_and_daily_wait(self):
        reply = Response(429, {'Retry-After': '90'}, {'error': {'details': [{
            '@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '120.5s'}]}})
        trial = self.trial(transport=lambda *_: reply)
        result = trial.attempt('rate', FLASH_CALL)
        self.assertEqual((result.reason, result.retry_at), ('provider_rate_limit', self.now + 120.5))
        restarted = self.trial()
        self.assertEqual(restarted.attempt('other-flash', FLASH_CALL).retry_at, self.now + 120.5)
        self.assertEqual(restarted.attempt('decision', DECISION_CALL).state, 'complete')
        self.now += 121
        daily = Response(429, {}, {'error': {'details': [{'@type': 'type.googleapis.com/google.rpc.QuotaFailure',
            'violations': [{'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier'}]}]}})
        result = self.trial(transport=lambda *_: daily).attempt('daily', FLASH_CALL)
        self.assertEqual((result.reason, result.retry_at), ('provider_daily_quota', pacific_day(self.now)[1]))
        self.assertEqual(restarted.attempt('later', FLASH_CALL).reason, 'provider_daily_quota')

    def test_http_date_retry_after_and_no_error_body_logging(self):
        header = format_datetime(datetime.fromtimestamp(self.now + 95, timezone.utc), usegmt=True)
        trial = self.trial(transport=lambda *_: Response(503, {'retry-after': header},
                                                        {'error': {'message': 'opaque'}}))
        self.assertEqual(trial.attempt('retry-after', FLASH_CALL).retry_at, self.now + 95)
        self.assertNotIn('opaque', str(trial.ledger.history()))

    def test_permanent_failures_no_fallback_or_extra_retry(self):
        for status, reason in [(401, 'authentication'), (403, 'permission'),
                               (404, 'model_or_endpoint_unavailable'), (400, 'request_or_configuration')]:
            trial = self.trial(transport=lambda *_: Response(status, {}, {}))
            self.assertEqual(trial.attempt(f'case-{status}', DECISION_CALL).reason, reason)
            self.assertEqual(trial.attempt(f'case-{status}', DECISION_CALL).state, 'held')
        self.assertEqual(len(trial.ledger.history()), 4)
        self.assertTrue(all(row['model'] == DECISION for row in trial.ledger.history()))

    def test_rest_transport_sends_once_and_never_follows_redirect(self):
        class Reply(BytesIO):
            code = 200
            headers = {}

        opener = Mock()
        opener.open.return_value = Reply(json.dumps(decision_response().data).encode())
        with patch('dart_v2.gemini_trial.build_opener', return_value=opener) as build:
            result = _post(ENDPOINTS[DECISION], DECISION_CALL.body, 'placeholder')
        self.assertEqual(result.status, 200)
        build.assert_called_once_with(NoRedirect)
        opener.open.assert_called_once()
        request = opener.open.call_args.args[0]
        self.assertEqual((request.get_method(), request.full_url, request.data),
                         ('POST', ENDPOINTS[DECISION], DECISION_CALL.body))
        self.assertEqual(request.get_header('X-goog-api-key'), 'placeholder')
        self.assertNotIn('placeholder', request.full_url)
        self.assertIsNone(NoRedirect().redirect_request(request, None, 302, '', {}, 'https://example.invalid'))

    def test_unknown_in_flight_attempt_remains_charged(self):
        trial = self.trial()
        self.assertIsInstance(trial.ledger.reserve('test-project', 'mock', 'crash', FLASH_CALL, self.now,
                                                  self.limits[FLASH], None, 3, None), tuple)
        self.assertEqual(self.trial().attempt('crash', FLASH_CALL).reason, 'in_flight_or_interrupted')
        self.assertEqual(trial.ledger.history()[0]['state'], 'reserved')

    def test_completed_operation_and_payload_conflict_do_not_send(self):
        self.assertEqual(self.trial().attempt('same', FLASH_CALL).state, 'complete')
        self.assertEqual(self.trial().attempt('same', FLASH_CALL).state, 'already_complete')
        changed = flash_call('different fixture', max_output_tokens=64)
        self.assertEqual(self.trial().attempt('same', changed).reason, 'operation_payload_conflict')
        self.assertEqual(len(self.calls), 1)

    def test_live_gates_and_paid_fields_without_real_transport(self):
        approved = LiveApproval('test-project', self.limits, True, True, 2)
        denied = LiveApproval('test-project', self.limits, True, False, 2)
        self.assertEqual(self.trial(live=True, transport=None).attempt('one', FLASH_CALL).reason,
                         'live_free_project_or_limits_unverified')
        self.assertEqual(self.trial(live=True, transport=None, approval=denied).attempt('one', FLASH_CALL).reason,
                         'live_free_project_or_limits_unverified')
        trial = self.trial(live=True, transport=None, approval=approved)
        self.assertEqual(trial.attempt('one', FLASH_CALL).reason, 'live_test_key_missing_or_invalid')
        paid = json.loads(FLASH_CALL.body)
        paid['serviceTier'] = 'PRIORITY'
        self.assertEqual(trial.attempt('one', Call(FLASH, json.dumps(paid).encode())).reason,
                         'model_or_request_not_allowed')
        self.assertEqual(trial.attempt('one', Call('gemini-paid', b'{}')).reason, 'model_or_request_not_allowed')
        self.assertFalse(self.db.exists())
        with patch.dict(os.environ, {KEY_ENV: 'mock-only'}), patch('dart_v2.gemini_trial._post',
                    side_effect=[flash_response(), decision_response()]) as mock_post:
            self.assertEqual(trial.attempt('one', FLASH_CALL).state, 'complete')
            self.assertEqual(trial.attempt('two', DECISION_CALL).state, 'complete')
            self.assertEqual(self.trial(live=True, transport=None, approval=approved).attempt('three', FLASH_CALL)
                             .reason, 'live_trial_limit')
            self.assertEqual(mock_post.call_count, 2)
        self.assertNotIn('mock-only', self.db.read_bytes().decode('utf-8', errors='ignore'))

    def test_live_accepts_dotted_auth_key_without_accepting_header_breaks(self):
        approved = LiveApproval('test-project', self.limits, True, True, 2)
        trial = self.trial(live=True, transport=None, approval=approved)
        with patch('dart_v2.gemini_trial._post', return_value=flash_response()) as mock_post:
            with patch.dict(os.environ, {KEY_ENV: 'AQ.fixture\r\nX-Test: injected'}):
                self.assertEqual(trial.attempt('one', FLASH_CALL).reason, 'live_test_key_missing_or_invalid')
                mock_post.assert_not_called()
            with patch.dict(os.environ, {KEY_ENV: 'AQ.fixture-only'}):
                self.assertEqual(trial.attempt('one', FLASH_CALL).state, 'complete')
            mock_post.assert_called_once_with(ENDPOINTS[FLASH], FLASH_CALL.body, 'AQ.fixture-only')
