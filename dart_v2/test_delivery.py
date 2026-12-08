"""DART-012B dashboard delivery: offline tests (outbox file in a temporary folder, mock AI, no sockets)."""
import json
import sqlite3
from contextlib import closing, redirect_stdout
from io import StringIO
from unittest.mock import patch

from . import delivery as dl
from . import parallel as pl
from .gemini_contract import Response
from .test_importance_eval import mock_decision
from .test_parallel import ITEMS, Base

ONE = [ITEMS[0]]            # BNK금융지주 supply contract: a target, graded normal by the mock
RECEIPT = ITEMS[0][0]
# The v1 table as dashboard_outbox._connect makes it (CREATE, then the two later columns).
V1_OUTBOX = ['''CREATE TABLE IF NOT EXISTS outbox (
        event_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, delivered_at TEXT, last_status INTEGER
    )''', 'ALTER TABLE outbox ADD COLUMN next_attempt_at TEXT', 'ALTER TABLE outbox ADD COLUMN last_error TEXT']


def grade_row(final, *, model=None, probabilities=None, reasons=(), detail=None):
    return {'final_grade': final, 'model_grade': model, 'reasons': json.dumps(list(reasons)), 'detail': detail,
            'probabilities': json.dumps(probabilities) if probabilities else None}


class MappingTest(Base):
    def test_grades_map_to_dashboard_importance(self):
        self.assertEqual(dl.importance_for(grade_row('critical', model='critical')), ('send', 'high'))
        self.assertEqual(dl.importance_for(grade_row('normal', model='normal')), ('send', 'normal'))
        self.assertEqual(dl.importance_for(grade_row('exclude', model='exclude')), ('exclude', None))

    def test_review_takes_the_higher_of_the_two_most_probable_grades(self):
        p = {'exclude': 0.03, 'normal': 0.37, 'critical': 0.60}
        self.assertEqual(dl.importance_for(grade_row('review', model='critical', probabilities=p,
                                                     reasons=['low_confidence'])), ('send', 'high'))
        p = {'exclude': 0.2, 'normal': 0.7, 'critical': 0.1}
        self.assertEqual(dl.importance_for(grade_row('review', model='normal', probabilities=p,
                                                     reasons=['low_confidence'])), ('send', 'normal'))
        p = {'exclude': 0.5, 'normal': 0.1, 'critical': 0.4}   # exclude first, critical second -> critical
        self.assertEqual(dl.importance_for(grade_row('review', model='exclude', probabilities=p,
                                                     reasons=['critical_guard'])), ('send', 'high'))
        p = {'exclude': 0.52, 'normal': 0.45, 'critical': 0.03}
        self.assertEqual(dl.importance_for(grade_row('review', model='exclude', probabilities=p,
                                                     reasons=['low_confidence'])), ('send', 'normal'))

    def test_review_without_probabilities_uses_the_model_grade_and_failures_are_not_sent(self):
        self.assertEqual(dl.importance_for(grade_row('review', model='critical')), ('send', 'high'))
        self.assertEqual(dl.importance_for(grade_row('review')), ('failed', 'no_grade'))
        self.assertEqual(dl.importance_for(grade_row('review', detail='provider_error')),
                         ('failed', 'provider_error'))

    def test_size_limits_match_v1(self):
        ok = {'analysis': 'a' * dl.MAX_AI_CHARS}
        self.assertIsNone(dl.size_error(ok, dl.encode(ok)))
        long = {'analysis': 'a' * (dl.MAX_AI_CHARS + 1)}
        self.assertEqual(dl.size_error(long, dl.encode(long)), 'ai_text_too_long')
        wide = {'analysis': '😀' * 20_001}                       # two UTF-16 units each
        self.assertEqual(dl.size_error(wide, dl.encode(wide)), 'ai_text_too_long')
        heavy = {'analysis': '가' * 30_000}                      # 90,000 UTF-8 bytes
        self.assertEqual(dl.size_error(heavy, dl.encode(heavy)), 'payload_too_large')
        self.assertEqual(dl.size_error({'analysis': ' '}, '{}'), 'missing_ai_text')


class DeliveryTest(Base):
    def setUp(self):
        super().setUp()
        self.outbox = self.home / 'v1' / 'dashboard_outbox.sqlite3'
        self.outbox.parent.mkdir()
        self.make_outbox(V1_OUTBOX)

    def make_outbox(self, statements):
        self.outbox.unlink(missing_ok=True)
        with closing(sqlite3.connect(self.outbox)) as db:
            for sql in statements:
                db.execute(sql)
            db.commit()

    def outbox_rows(self):
        with closing(sqlite3.connect(self.outbox)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute('SELECT * FROM outbox ORDER BY event_id')]

    def live(self, items=ONE, environ=None, **kw):
        return self.run_once(items, mode='live', outbox=str(self.outbox), environ=environ or {}, **kw)

    def delivery(self, receipt=RECEIPT):
        rows = self.store.rows('SELECT * FROM deliveries WHERE receipt=?', (receipt,))
        return rows[0] if rows else None

    def test_off_by_default_writes_nothing(self):
        out = self.live()
        self.assertNotIn('delivery', out)
        self.assertEqual(self.grade(RECEIPT)['final_grade'], 'normal')
        self.assertEqual(self.outbox_rows(), [])
        self.assertEqual(self.store.rows('SELECT COUNT(*) AS n FROM deliveries')[0]['n'], 0)
        self.assertEqual(dl.summary(self.store, {})['mode'], 'off')

    def test_switched_on_inserts_the_v1_payload_once(self):
        dl.switch(self.store, True, self.clock())
        out = self.live()
        self.assertEqual(out['delivery'], {'inserted': 1})
        [row] = self.outbox_rows()
        self.assertEqual((row['event_id'], row['state'], row['attempts'], row['last_error']),
                         (f'dart:{RECEIPT}', 'pending', 0, None))
        payload = json.loads(row['payload'])
        self.assertEqual(list(payload), ['source', 'source_id', 'receipt_no', 'company', 'title', 'url',
                                         'published_at', 'published_at_original', 'monitor_groups', 'sector',
                                         'disclosure_type', 'analysis', 'importance', 'importance_version'])
        self.assertEqual(payload['title'], 'BNK금융지주 - 단일판매ㆍ공급계약체결')
        self.assertEqual(payload['disclosure_type'], '단일판매ㆍ공급계약체결')
        self.assertEqual((payload['source'], payload['source_id'], payload['receipt_no']), ('dart', RECEIPT, RECEIPT))
        self.assertEqual((payload['importance'], payload['importance_version']), ('normal', 1))
        self.assertIsNone(payload['published_at'])
        self.assertIsNone(payload['sector'])
        self.assertIn('BAMK_BL', payload['monitor_groups'])
        self.assertEqual(payload['analysis'], self.store.rows('SELECT output FROM summaries')[0]['output'])
        self.assertEqual(row['payload'], dl.encode(payload))
        self.assertEqual(self.delivery()['state'], 'inserted')
        # A later run offers nothing again, even after the grade is rewritten.
        self.clock.now += 600
        self.assertEqual(self.live()['delivery'], {})
        self.assertEqual(len(self.outbox_rows()), 1)

    def test_an_existing_event_is_left_untouched(self):
        with closing(sqlite3.connect(self.outbox)) as db:
            db.execute("INSERT INTO outbox (event_id, payload, state, created_at) VALUES (?,?,?,?)",
                       (f'dart:{RECEIPT}', '{"v1":true}', 'delivered', '2026-12-04T00:00:00+00:00'))
            db.commit()
        dl.switch(self.store, True, self.clock())
        self.assertEqual(self.live()['delivery'], {'duplicate': 1})
        [row] = self.outbox_rows()
        self.assertEqual((row['payload'], row['state']), ('{"v1":true}', 'delivered'))

    def test_a_different_outbox_table_gets_nothing_and_grading_goes_on(self):
        self.make_outbox(V1_OUTBOX + ['ALTER TABLE outbox ADD COLUMN extra TEXT'])
        dl.switch(self.store, True, self.clock())
        out = self.live()
        self.assertEqual(out['delivery'], {'hold_schema': 1, 'attention': 'outbox_columns_differ'})
        self.assertEqual(self.outbox_rows(), [])
        self.assertEqual(self.grade(RECEIPT)['final_grade'], 'normal')
        self.assertEqual(dl.summary(self.store, {})['ATTENTION'], 'outbox_columns_differ')
        # Once the table is right again, the held row goes in and the warning clears.
        self.make_outbox(V1_OUTBOX)
        self.clock.now += 600
        self.assertEqual(self.live()['delivery'], {'inserted': 1})
        self.assertIsNone(dl.summary(self.store, {})['ATTENTION'])

    def test_a_missing_outbox_is_never_created(self):
        self.outbox.unlink()
        dl.switch(self.store, True, self.clock())
        self.assertEqual(self.live()['delivery'], {'pending': 1, 'attention': 'outbox_missing'})
        self.assertFalse(self.outbox.exists())
        out = self.run_once(ONE, mode='live', outbox=None, environ={})
        self.assertEqual(out['delivery'], {'pending': 1, 'attention': 'outbox_not_configured'})

    def test_oversize_text_is_held_not_cut(self):
        self.live()                                           # graded while off
        with self.store.db() as db:
            db.execute('UPDATE summaries SET output=?', ('a' * (dl.MAX_AI_CHARS + 1),))
        out = dl.deliver(self.store, str(self.outbox), 0, self.clock())
        self.assertEqual(out, {'hold_size': 1})
        self.assertEqual(self.delivery()['reason'], 'ai_text_too_long')
        self.assertEqual(self.outbox_rows(), [])

    def test_environment_forces_off_and_grades_before_the_switch_are_not_sent(self):
        self.run_once(ONE, mode='live')                       # graded while off
        dl.switch(self.store, True, self.clock() + 1)
        self.clock.now += 600
        self.assertEqual(self.live(environ={dl.MODE_ENV: 'off'}).get('delivery'), None)
        self.assertEqual(self.live()['delivery'], {})        # its grade is older than the switch
        self.assertEqual(self.outbox_rows(), [])

    def test_exclude_is_recorded_and_not_sent(self):
        self.decision = iter([Response(200, {}, mock_decision('exclude'))])
        dl.switch(self.store, True, self.clock())
        self.assertEqual(self.live()['delivery'], {'skipped_exclude': 1})
        self.assertEqual(self.outbox_rows(), [])

    def test_a_provider_failure_is_retried_once_then_sent(self):
        fail = Response(500, {}, {'error': {'code': 500, 'message': 'mock'}})
        self.decision = iter([fail, fail, Response(200, {}, mock_decision('critical'))])
        dl.switch(self.store, True, self.clock())
        self.live()
        self.clock.now += 600
        out = self.live()
        self.assertEqual(self.grade(RECEIPT)['detail'], 'provider_error')
        self.assertEqual(out['delivery'], {})                 # not sent, waiting for the retry delay
        self.clock.now += dl.RETRY_DELAY
        out = self.live()
        self.assertEqual(out['retries'], 1)
        self.assertEqual(out['delivery'], {'inserted': 1})
        self.assertEqual(json.loads(self.outbox_rows()[0]['payload'])['importance'], 'high')
        self.assertEqual(self.delivery()['attempts'], 2)

    def test_a_second_failure_is_final(self):
        fail = Response(500, {}, {'error': {'code': 500, 'message': 'mock'}})
        self.decision = iter([fail] * 4)
        dl.switch(self.store, True, self.clock())
        for _ in range(2):
            self.live()
            self.clock.now += 600
        self.clock.now += dl.RETRY_DELAY
        self.assertEqual(self.live()['retries'], 1)
        self.assertEqual(self.state(RECEIPT)['state'], 'decision')
        self.clock.now += 600
        out = self.live()
        self.assertEqual(out['delivery'], {'failed': 1})
        self.assertEqual((self.delivery()['state'], self.delivery()['reason']), ('failed', 'provider_error'))
        self.assertEqual(self.outbox_rows(), [])
        self.clock.now += dl.RETRY_DELAY
        self.assertEqual(self.live()['retries'], 0)

    def test_replay_and_smoke_modes_never_deliver(self):
        dl.switch(self.store, True, self.clock())
        out = self.run_once(ONE, mode='replay', outbox=str(self.outbox), environ={})
        self.assertNotIn('delivery', out)
        self.assertEqual(self.outbox_rows(), [])

    def test_cli_switch_and_status(self):
        db = str(self.store.path)
        with patch.object(pl.time, 'time', return_value=self.clock()):
            for args, mode in ((['delivery'], 'off'), (['delivery', '--on'], 'live'), (['delivery', '--off'], 'off')):
                buffer = StringIO()
                with redirect_stdout(buffer), patch.dict('os.environ', {}, clear=False):
                    self.assertEqual(pl.main(['--db', db] + args), 0)
                self.assertEqual(json.loads(buffer.getvalue())['setting'], mode)
        buffer = StringIO()
        with redirect_stdout(buffer):
            pl.main(['--db', db, 'status'])
        self.assertIn('delivery', json.loads(buffer.getvalue()))


class PolicyV4Test(Base):
    def test_runner_pins_criteria_v4_and_keeps_v3(self):
        from . import importance_eval as ie
        record = pl.pins()['record']
        self.assertEqual((record['decision_prompt'], record['criteria_sha256']),
                         ('dart012-decision-v4', ie.CRITERIA_V4_SHA256))
        self.assertEqual(record['policy_version'], 'dart008-policy-v3-provisional')   # engine thresholds unchanged
        v3 = ie.load_criteria()
        self.assertEqual(v3['types']['convertible_bond']['text'],
                         '전환사채·교환사채·신주인수권부사채 발행 공시는 일반으로 판단하세요.')
        v4 = ie.load_criteria_v4()
        self.assertNotIn('일반으로 판단하세요', v4['types']['convertible_bond']['text'])
        self.assertIn('2천억', v4['types']['convertible_bond']['text'])
        self.assertIn('3% 수준', v4['types']['supply_contract']['text'])
        self.assertIn('알림 제외', v4['types']['other']['text'])
        changed = {k for k in v3['types'] if v3['types'][k]['text'] != v4['types'][k]['text']}
        self.assertEqual(changed, {'convertible_bond', 'supply_contract', 'correction', 'other'})
        # 'other' now gets a criteria paragraph; v3 'other' stays the bare instructions.
        self.assertEqual(ie.build_decision_instructions(['other'], v3), ie.INSTRUCTIONS)
        self.assertIn(v4['types']['other']['text'], ie.build_decision_instructions(['other'], v4))

    def test_v4_file_is_pinned(self):
        from . import importance_eval as ie
        with self.assertRaises(ValueError):
            ie.load_criteria(ie.CRITERIA_V4, ie.CRITERIA_SHA256, ie.PROMPT_VERSION_V4)
        with self.assertRaises(ValueError):
            ie.load_criteria(ie.CRITERIA_V4, ie.CRITERIA_V4_SHA256)   # v3 format check refuses v4
