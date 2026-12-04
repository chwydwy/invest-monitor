import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import replay
from . import test_gemini_trial as fixtures
from .gemini_budget import Limits
from .gemini_contract import DECISION, FLASH, Response
from .gemini_smoke import DECISION_ID, FLASH_ID, SAMPLE, smoke
from .gemini_trial import ENDPOINTS, Trial


class GeminiSmokeTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(replay, 'gettempdir', return_value=temp))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.db = Path(temp) / replay.TEST_DIRECTORY / 'smoke.sqlite3'
        self.calls = []

    def trial(self, *responses):
        replies = iter(responses)

        def transport(url, body):
            self.calls.append((url, json.loads(body)))
            reply = next(replies)
            if isinstance(reply, BaseException):
                raise reply
            return reply

        limits = {model: Limits(5, 50_000, 5) for model in (FLASH, DECISION)}
        return Trial(self.db, project='mock-smoke', models=limits, transport=transport, max_attempts=1)

    def test_exact_order_same_sentence_and_no_repeat(self):
        decision = fixtures.decision_response()
        decision.data['answers']['importance'].update(
            choice='approved', probabilities={'approved': 0.9, 'not_confirmed': 0.1})
        status, rows = smoke(self.trial(fixtures.flash_response(), decision))
        self.assertEqual(status, 'complete')
        self.assertEqual([row['operation'] for row in rows], [FLASH_ID, DECISION_ID])
        self.assertEqual([url for url, _ in self.calls], [ENDPOINTS[FLASH], ENDPOINTS[DECISION]])
        self.assertEqual(self.calls[1][1]['input'], SAMPLE)
        self.assertTrue(self.calls[0][1]['contents'][0]['parts'][0]['text'].endswith(SAMPLE))
        self.assertEqual(self.calls[0][1]['generationConfig']['maxOutputTokens'], 64)
        self.assertEqual([row['finish_reason'] for row in rows], ['STOP', None])
        self.assertEqual(smoke(self.trial())[0], 'already_started')
        self.assertEqual(len(self.calls), 2)

    def test_flash_truncation_stops_without_decision_even_after_restart(self):
        result = Response(200, {}, {'candidates': [{'finishReason': 'MAX_TOKENS'}]})
        status, rows = smoke(self.trial(result))
        self.assertEqual(status, 'flash_held:truncated_answer')
        self.assertEqual([(r['operation'], r['finish_reason']) for r in rows], [(FLASH_ID, 'MAX_TOKENS')])
        self.assertEqual(smoke(self.trial())[0], 'already_started')
        self.assertEqual(len(self.calls), 1)

    def test_flash_wrong_language_stops_despite_normal_http_response(self):
        reply = Response(200, {}, {'candidates': [{
            'finishReason': 'STOP', 'content': {'parts': [{'text': 'Synthetic summary.'}]}}]})
        status, rows = smoke(self.trial(reply))
        self.assertEqual(status, 'flash_output_not_one_korean_sentence')
        self.assertEqual(rows[0]['http_status'], 200)
        self.assertEqual(len(self.calls), 1)

    def test_interrupted_reservation_cannot_be_sent_again(self):
        with self.assertRaises(SystemExit):
            smoke(self.trial(SystemExit(1)))
        status, rows = smoke(self.trial())
        self.assertEqual(status, 'already_started')
        self.assertEqual(rows[0]['state'], 'reserved')
        self.assertEqual(len(self.calls), 1)

    def test_decision_failure_does_not_make_third_request(self):
        status, rows = smoke(self.trial(fixtures.flash_response(), Response(403, {}, {})))
        self.assertEqual(status, 'decision_held:permission')
        self.assertEqual([row['http_status'] for row in rows], [200, 403])
        self.assertEqual(smoke(self.trial())[0], 'already_started')
        self.assertEqual(len(self.calls), 2)
