"""DART-011B parallel runner: offline tests (mock Gemini transport, fixed RSS, no sockets)."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import grade_engine as ge
from . import parallel as pl
from . import viewer_text as vt
from .gemini_contract import DECISION, FLASH, Response
from .gemini_trial import ENDPOINTS
from .test_importance_eval import mock_decision
from .test_summary_eval import mock_reply

NOW = datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc).timestamp()   # Friday 10:00 KST
SUMMARY = '공시 입력을 요약한 모의 응답이다.\n- 계약금액: 1,200억원\n\n투자자 유의사항:\n변동될 수 있음.'
ITEMS = [
    ('20261204000101', '(코스피) BNK금융지주 - 단일판매ㆍ공급계약체결', 'BNK금융지주'),
    ('20261204000102', '(코스피) BNK금융지주 - 연결재무제표기준영업(잠정)실적(공정공시)', 'BNK금융지주'),
    ('20261204000103', '(코스닥) 목록밖회사 - 주요사항보고서(유상증자결정)', '목록밖회사'),
    ('20261204000104', '(코스피) CJ - [기재정정]타법인주식및출자증권취득결정', 'CJ'),
    ('20261204000105', '(코스피) BGF리테일 - 투자판단관련주요경영사항', 'BGF리테일'),
]
BODIES = {
    '20261204000101': '단일판매ㆍ공급계약 체결\n계약금액 1,200억원\n최근 매출액 대비 15.2%\n계약기간 2026-12-04 ~ 2027-12-31',
    '20261204000104': '정정신고(보고)\n정정사항\n항목 정정전 정정후\n취득금액 1,000억원 1,500억원\n취득목적 사업 확장',
    '20261204000105': '투자판단 관련 주요경영사항\n' + '\n'.join(
        f'{i:05d} 사업 현황 설명 줄이다 가나다라마바사 아자차카타파하 ' * 2 for i in range(2_000)) + '\n투자금액 9,876억원',
}


def rss(items, title='DART-011B 시험 RSS'):
    rows = ''.join(f'<item><title>{t}</title><dc:creator>{c}</dc:creator>'
                   f'<link>https://dart.fss.or.kr/dsaf001/main.do?rcpNo={r}</link>'
                   f'<pubDate>Fri, 04 Dec 2026 10:00:00 +0900</pubDate></item>' for r, t, c in reversed(items))
    return (f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<channel><title>{title}</title>{rows}</channel></rss>').encode('utf-8')


def flash_reply(text=SUMMARY, tier='standard', status=200):
    if status != 200:
        return Response(status, {}, {'error': {'code': status, 'message': 'mock'}})
    response = mock_reply(text)
    response.data['usageMetadata'] = {'promptTokenCount': 500, 'candidatesTokenCount': 200,
                                      'totalTokenCount': 700, 'serviceTier': tier}
    return response


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0)


class Base(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.enterContext(patch('dart_v2.gemini_trial._post', side_effect=AssertionError('No live API')))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fake_temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(pl, 'gettempdir', return_value=str(self.fake_temp)))
        self.store = pl.Store(self.home / 'state' / 'parallel.sqlite3')
        self.pinned = pl.pins()
        self.rules = pl.V1Rules()
        self.clock = Clock()
        self.calls = []
        self.flash = None      # optional iterator of Flash replies
        self.decision = None   # optional iterator of Decision replies

    def transport(self, url, body):
        self.calls.append((url, body, self.clock()))
        self.assertEqual(self.store.rows("SELECT COUNT(*) AS n FROM calls WHERE state='reserved'")[0]['n'], 1)
        if url == ENDPOINTS[FLASH]:
            return next(self.flash) if self.flash else flash_reply()
        self.assertEqual(url, ENDPOINTS[DECISION])
        if self.decision:
            return next(self.decision)
        return Response(200, {}, mock_decision('critical' if 'CJ'.encode() in body else 'normal'))

    def run_once(self, items=ITEMS, *, transport=True, **kw):
        kw.setdefault('reader', pl.fixed_reader(BODIES))
        return pl.run_once(self.store, rules=self.rules, pinned=self.pinned, clock=self.clock, sleep=self.clock.sleep,
                           rss=rss(items) if items is not None else None,
                           transport=self.transport if transport else None, **kw)

    def state(self, receipt):
        return self.store.rows('SELECT state, reason FROM items WHERE receipt=?', (receipt,))[0]

    def grade(self, receipt):
        rows = self.store.rows('SELECT * FROM grades WHERE receipt=?', (receipt,))
        return rows[0] if rows else None


class PipelineTest(Base):
    def test_fixed_rss_runs_the_whole_flow_and_a_rerun_changes_nothing(self):
        first = self.run_once()
        self.assertEqual(first['collect']['added'], 5)
        self.assertEqual(self.state('20261204000103'), {'state': 'not_target', 'reason': 'v1_group'})
        self.assertEqual(self.state('20261204000102')['state'], 'earnings')
        self.assertEqual(self.store.rows('SELECT COUNT(*) AS n FROM earnings_queue')[0]['n'], 1)
        self.assertEqual(self.grade('20261204000101')['final_grade'], 'normal')
        self.assertIsNone(self.grade('20261204000105')['detail'])
        self.assertEqual(self.grade('20261204000105')['final_grade'], 'normal')
        long = self.store.rows("SELECT * FROM summaries WHERE receipt='20261204000105'")[0]
        self.assertEqual((long['input_chars'], long['input_limit'], long['cut']),
                         (len(BODIES['20261204000105']), 30_000, 'line'))
        self.assertLessEqual(long['sent_chars'], 30_000)
        correction = self.grade('20261204000104')
        self.assertEqual(correction['model_grade'], 'critical')
        self.assertEqual((correction['rule_applied'], correction['final_with_rule']), (1, 'review'))
        relation = self.store.rows('SELECT * FROM relations WHERE receipt=?', ('20261204000104',))[0]
        self.assertIn('evidence', json.loads(relation['family']))
        # Three Flash and three Decision calls (the long body as its front part), spaced by the intervals.
        models = [u for u, _, _ in self.calls]
        self.assertEqual(models.count(ENDPOINTS[FLASH]), 3)
        self.assertEqual(models.count(ENDPOINTS[DECISION]), 3)
        flash_times = [t for u, _, t in self.calls if u == ENDPOINTS[FLASH]]
        self.assertGreaterEqual(flash_times[1] - flash_times[0], pl.INTERVAL[FLASH])
        self.assertEqual({r['state'] for r in self.store.rows('SELECT state FROM calls')}, {'done'})
        before = self.store.rows('SELECT * FROM grades ORDER BY receipt')
        self.clock.now += 600
        second = self.run_once()
        self.assertEqual(second['collect']['added'], 0)
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(self.store.rows('SELECT * FROM grades ORDER BY receipt'), before)
        self.assertEqual(json.loads(self.store.rows('SELECT pins FROM runs ORDER BY id LIMIT 1')[0]['pins'])
                         ['input_chars'], 30_000)

    def test_both_finals_match_the_engine(self):
        self.run_once()
        for grade in self.store.rows('SELECT * FROM grades'):
            if grade['detail'] in ('input_over_tpm',):
                continue
            engine = pl.engine_input(self.store, grade['receipt'])
            result = ge.evaluate(engine, self.pinned['policy'])
            self.assertEqual(grade['final_grade'], result.final_grade)
            self.assertEqual(grade['policy_sha256'], self.pinned['record']['policy_sha256'])
            rule = engine.is_correction and result.model_grade == 'critical'
            self.assertEqual(grade['final_with_rule'], 'review' if rule else result.final_grade)

    def test_a_body_up_to_the_limit_is_sent_unchanged(self):
        self.run_once([ITEMS[0]])
        row = self.store.rows("SELECT * FROM summaries WHERE receipt='20261204000101'")[0]
        body = BODIES['20261204000101']
        self.assertEqual((row['input_chars'], row['sent_chars'], row['cut']), (len(body), len(body), None))
        case = pl.case_of(self.store, self.store.rows("SELECT * FROM items WHERE receipt='20261204000101'")[0])
        self.assertEqual(self.calls[0][1], pl.flash_call(pl.prompt_for(case), max_output_tokens=pl.SUMMARY_TOKENS).body)

    def test_long_body_is_summarized_from_its_front_part_and_checked_against_it(self):
        self.flash = iter([flash_reply('앞부분 요약이다.\n- 투자금액: 9,876억원\n\n투자자 유의사항:\n변동될 수 있음.')])
        self.run_once([ITEMS[4]])
        request = self.calls[0][1].decode('utf-8')
        self.assertNotIn('9,876', request)                     # the tail was not sent
        self.assertIn('00000 사업 현황', request)
        row = self.store.rows("SELECT * FROM summaries WHERE receipt='20261204000105'")[0]
        self.assertEqual(row['state'], 'summarized')
        self.assertGreaterEqual(json.loads(row['trace_counts'])['unsupported_number'], 1)   # checked against the front
        self.assertNotIn('9,876', row['numbers'])
        item = self.store.rows("SELECT * FROM items WHERE receipt='20261204000105'")[0]
        self.assertEqual(len(pl.sent_case(self.store, item)['input']), row['sent_chars'])
        self.assertEqual(len(pl.case_of(self.store, item)['input']), row['input_chars'])
        self.assertEqual(self.grade('20261204000105')['final_grade'], 'normal')   # cut alone is not review

    def test_input_still_over_the_tpm_line_after_the_cut_is_review(self):
        bodies = dict(BODIES, **{'20261204000105': '가나다라마바사아\n' * 30_000})
        self.run_once([ITEMS[4]], reader=pl.fixed_reader(bodies), input_chars=400_000)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.grade('20261204000105')['detail'], 'input_over_tpm')
        row = self.store.rows("SELECT * FROM summaries WHERE receipt='20261204000105'")[0]
        self.assertEqual((row['state'], row['input_limit'], row['sent_chars']), ('skipped', 400_000, 270_000))

    def test_cut_rules_and_the_limit_setting(self):
        self.assertEqual(pl.cut_input('가\n나', 10), ('가\n나', None))
        text = '\n'.join(['가' * 9] * 10)                         # 99 characters, a line break every 10
        front, cut = pl.cut_input(text, 45)
        self.assertEqual((front, cut), ('\n'.join(['가' * 9] * 4), 'line'))
        self.assertTrue(text.startswith(front))
        self.assertEqual(pl.cut_input('짧은 머리\n' + '가' * 100, 50), ('짧은 머리\n' + '가' * 44, 'char'))
        self.assertEqual(pl.input_limit(environ={}), 30_000)
        self.assertEqual(pl.input_limit(environ={pl.INPUT_CHARS_ENV: '50000'}), 50_000)
        self.assertEqual(pl.input_limit(30_000, environ={pl.INPUT_CHARS_ENV: '50000'}), 30_000)
        for bad in (999, 400_001):
            with self.assertRaises(ValueError):
                pl.input_limit(bad)

    def test_v1_lists_come_from_the_v1_root_and_modules_must_match(self):
        root = self.home / 'v1checkout'
        for name in pl.V1_MODULES + pl.V1_LISTS:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes((pl.ROOT / name).read_bytes())
        self.assertEqual(pl.V1Rules(root).root, root)
        self.assertEqual(pl.v1_root(environ={pl.V1_ROOT_ENV: str(root)}), root)
        self.assertEqual(pl.v1_root(environ={}), pl.ROOT)
        (root / pl.V1_MODULES[0]).write_bytes((pl.ROOT / pl.V1_MODULES[0]).read_bytes() + b'\n# changed\n')
        self.assertEqual(pl.v1_module_differences(root), [pl.V1_MODULES[0]])
        with self.assertRaises(ValueError):
            pl.V1Rules(root)

    def test_dry_run_reads_and_filters_without_calls(self):
        out = self.run_once(transport=False)
        self.assertEqual(out['ai'], {})
        self.assertEqual(self.calls, [])
        self.assertEqual(self.state('20261204000101')['state'], 'summary')

    def test_unreadable_body_ends_as_review_after_three_reads(self):
        reader = pl.fixed_reader({})
        for _ in range(pl.BODY_ATTEMPTS):
            self.run_once([ITEMS[0]], reader=reader, transport=False)
            self.clock.now += 60
        self.assertEqual(self.grade('20261204000101')['detail'], 'body_unavailable')
        self.assertEqual(self.grade('20261204000101')['final_grade'], 'review')

    def test_the_run_request_cap_does_not_use_up_body_attempts(self):
        def capped(receipt):
            raise vt.ReadError('request_cap')
        for _ in range(pl.BODY_ATTEMPTS + 2):
            out = self.run_once([ITEMS[0]], reader=capped, transport=False)
            self.assertEqual(out['bodies'], {'body_deferred': 1})
            self.clock.now += 60
        row = self.store.rows("SELECT state, reason, body_attempts FROM items WHERE receipt='20261204000101'")[0]
        self.assertEqual(row, {'state': 'body', 'reason': 'request_cap', 'body_attempts': 0})
        self.assertIsNone(self.grade('20261204000101'))
        self.run_once(None, transport=False)   # the next run with requests left reads it as usual
        self.assertEqual(self.state('20261204000101')['state'], 'summary')
        # Other read errors still count.
        def broken(receipt):
            raise vt.ReadError('http_500')
        self.run_once([ITEMS[3]], reader=broken, transport=False)
        self.assertEqual(self.store.rows("SELECT body_attempts FROM items WHERE receipt='20261204000104'")[0]
                         ['body_attempts'], 1)

    def test_a_body_too_large_for_one_run_is_review_at_once(self):
        def too_large(receipt):
            raise vt.ReadError('body_too_large')
        out = self.run_once([ITEMS[0]], reader=too_large, transport=False)
        self.assertEqual(out['bodies'], {'body_too_large': 1})
        grade = self.grade('20261204000101')
        self.assertEqual((grade['detail'], grade['final_grade']), ('body_too_large', 'review'))
        self.assertEqual(self.state('20261204000101'), {'state': 'graded', 'reason': 'body_too_large'})

    def test_a_front_part_read_is_recorded_as_incomplete(self):
        whole = pl.fixed_reader(BODIES)

        def front(receipt):
            return dict(whole(receipt), complete=receipt != '20261204000105')
        self.run_once(reader=front)
        long = self.store.rows("SELECT * FROM summaries WHERE receipt='20261204000105'")[0]
        self.assertEqual((long['input_complete'], long['cut'], long['input_chars']),
                         (0, 'line', len(BODIES['20261204000105'])))
        self.assertEqual(self.store.rows("SELECT complete FROM bodies WHERE receipt='20261204000105'")[0]
                         ['complete'], 0)
        short = self.store.rows("SELECT input_complete FROM summaries WHERE receipt='20261204000101'")[0]
        self.assertEqual(short['input_complete'], 1)

    def test_live_readers_stop_after_the_front_part_and_limit_each_document(self):
        seen = {}
        with patch.object(vt, 'read_document', lambda r, get, **kw: seen.update(kw) or {}):
            pl.live_readers(pl.Http(self.store, max_requests=60), 30_000)['reader']('20261204000101')
        self.assertEqual(seen, {'stop_after': 30_000, 'max_gets': pl.DOC_GETS})
        self.assertEqual(pl.DOC_GETS, 20)


class FailureTest(Base):
    def test_provider_failure_twice_ends_as_review(self):
        self.flash = iter([flash_reply(status=500), flash_reply(status=500)])
        self.run_once([ITEMS[0]])
        self.assertEqual(self.state('20261204000101')['state'], 'summary')
        self.clock.now += 60
        self.run_once(None)
        self.assertEqual(self.grade('20261204000101')['detail'], 'provider_error')
        self.assertEqual(self.grade('20261204000101')['final_grade'], 'review')
        self.assertIn('ai_unavailable', json.loads(self.grade('20261204000101')['reasons']))

    def test_unanswerable_summary_is_review_not_exclude(self):
        self.flash = iter([flash_reply('영문 없음 형식 위반')])
        self.run_once([ITEMS[0]])
        self.assertEqual(self.grade('20261204000101')['detail'], 'summary_held')
        self.assertEqual(self.grade('20261204000101')['final_grade'], 'review')

    def test_budget_exhaustion_carries_then_reviews_after_24_hours(self):
        out = self.run_once([ITEMS[0]], run_caps={FLASH: 0, DECISION: 0})
        self.assertEqual(out['halt'], 'run_cap')
        self.assertEqual(self.calls, [])
        self.clock.now += pl.CARRY_SECONDS - 60
        self.run_once(None, transport=False)
        self.assertEqual(self.state('20261204000101')['state'], 'summary')
        self.clock.now += 120
        out = self.run_once(None, transport=False)
        self.assertEqual(out['carried_to_review'], 1)
        self.assertEqual(self.grade('20261204000101')['detail'], 'budget_exhausted')

    def test_daily_cap_counts_by_pacific_day(self):
        day, _ = pl.pacific_day(self.clock())
        with self.store.db() as db:
            for i in range(pl.DAILY_CAP[FLASH]):
                db.execute("INSERT INTO calls (receipt, model, started, pacific_day, estimated_input, state) "
                           "VALUES ('x', ?, ?, ?, 1, 'done')", (FLASH, self.clock() - 3600, day))
        out = self.run_once([ITEMS[0]])
        self.assertEqual(out['halt'], 'daily_cap')
        self.assertEqual(self.calls, [])

    def test_auth_permission_and_tier_set_the_stop_flag(self):
        for reply, reason in [(flash_reply(status=401), 'authentication'), (flash_reply(status=403), 'permission'),
                              (flash_reply(tier='priority'), 'unexpected_service_tier')]:
            with self.subTest(reason=reason):
                pl.set_stop(self.store, None, self.clock(), clear=True)
                with self.store.db() as db:
                    db.execute("DELETE FROM items")
                    db.execute("DELETE FROM summaries")
                    db.execute("DELETE FROM meta WHERE key='last_link'")
                self.flash = iter([reply])
                count = len(self.calls)
                out = self.run_once([ITEMS[0]])
                self.assertEqual(out['halt'], reason)
                self.assertEqual(self.store.get('stop')['reason'], reason)
                self.assertEqual(len(self.calls), count + 1)
                self.clock.now += 3600
                out = self.run_once(None)
                self.assertEqual(out['halt'], 'stopped')
                self.assertEqual(len(self.calls), count + 1)
        pl.set_stop(self.store, None, self.clock(), clear=True)
        self.flash = None
        self.run_once(None)
        self.assertEqual(self.grade('20261204000101')['final_grade'], 'normal')

    def test_decision_output_tokens_stop(self):
        self.decision = iter([Response(200, {}, mock_decision('normal', output_tokens=5))])
        out = self.run_once([ITEMS[0]])
        self.assertEqual(out['halt'], 'output_tokens')
        self.assertEqual(self.store.get('stop')['reason'], 'output_tokens')

    def test_daily_quota_without_a_time_zone_database_pauses_to_pacific_midnight(self):
        from zoneinfo import ZoneInfoNotFoundError
        daily = Response(429, {}, {'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED', 'details': [
            {'@type': 'type.googleapis.com/google.rpc.QuotaFailure',
             'violations': [{'quotaId': 'GenerateRequestsPerDayPerProjectPerModel'}]}]}})
        self.flash = iter([daily])
        with patch('dart_v2.gemini_trial.pacific_day', side_effect=ZoneInfoNotFoundError('none')):
            self.run_once([ITEMS[0]])
        self.assertEqual(self.store.get('pause_reason'), 'provider_daily_quota')
        self.assertEqual(self.store.get('pause_until'), pl.pacific_day(self.clock())[1])
        self.assertIsNone(self.store.get('stop'))

    def test_rate_limit_pauses_without_stopping(self):
        self.flash = iter([flash_reply(status=429)])
        out = self.run_once([ITEMS[0]])
        self.assertIsNone(self.store.get('stop'))
        self.assertGreater(self.store.get('pause_until'), self.clock())
        out = self.run_once(None)
        self.assertEqual(out['halt'], 'paused')

    def test_restart_closes_a_left_reservation(self):
        self.run_once([ITEMS[0]], transport=False)
        with self.store.db() as db:
            db.execute("INSERT INTO calls (receipt, model, started, pacific_day, estimated_input, state) "
                       "VALUES ('20261204000101', ?, ?, ?, 100, 'reserved')", (FLASH, self.clock(), 'x'))
            pl.Store.put(self.store, 'lock', {'at': self.clock() - 7200, 'pid': 1}, db)
        self.clock.now += 60
        out = self.run_once(None)
        self.assertEqual(out['recovered_reservations'], 1)
        states = [r['state'] for r in self.store.rows('SELECT state FROM calls ORDER BY id')]
        self.assertEqual(states[0], 'unknown_after_restart')
        self.assertEqual(self.grade('20261204000101')['final_grade'], 'normal')
        self.assertIsNone(self.store.get('lock'))

    def test_status_reports_the_first_day_checks(self):
        self.flash = iter([flash_reply(status=429)])
        content = rss(ITEMS[:1]).replace(b'</channel>', b'<item><title>x</title><link>https://dart.fss.or.kr/x</link>'
                                                        b'</item></channel>')
        pl.run_once(self.store, rules=self.rules, pinned=self.pinned, clock=self.clock, sleep=self.clock.sleep,
                    rss=content, reader=pl.fixed_reader(BODIES), transport=self.transport)
        with self.store.db() as db:
            db.execute("INSERT INTO gets (at, method, url, status, bytes, purpose) VALUES (?, 'GET', 'u', 503, 0, 'page')",
                       (self.clock(),))
        day = pl.status(self.store, self.clock())['last_24h']
        self.assertEqual((day['runs'], day['rss_items_read'], day['skipped_no_receipt']), (1, 2, 1))
        self.assertEqual((day['gets'], day['gets_failed'], day['http_429']), (1, 1, 1))

    def test_a_fresh_lock_blocks_a_second_run(self):
        self.store.put('lock', {'at': self.clock(), 'pid': 1})
        with self.assertRaises(RuntimeError):
            self.run_once([ITEMS[0]])


class CollectionTest(Base):
    def test_live_first_run_sets_the_boundary_then_a_missing_boundary_is_a_gap(self):
        out = pl.collect(self.store, rss(ITEMS[:2]), self.clock(), live=True)
        self.assertTrue(out['initialized'])
        self.assertEqual(self.store.rows('SELECT COUNT(*) AS n FROM items')[0]['n'], 0)
        out = pl.collect(self.store, rss(ITEMS[:3]), self.clock(), live=True)
        self.assertEqual((out['added'], out['gap']), (1, False))
        out = pl.collect(self.store, rss(ITEMS[3:]), self.clock(), live=True)
        self.assertEqual((out['added'], out['gap']), (2, True))
        gap = self.store.rows('SELECT * FROM gaps')[0]
        self.assertEqual(gap['day'], '2026-12-04')
        self.assertEqual(pl.days_to_recover(self.store, self.clock()), ['2026-12-04'])

    def test_receipt_is_read_from_any_rcpno_link_as_v1_does(self):
        self.assertEqual(pl.rss_receipt('https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261204000101'), '20261204000101')
        self.assertEqual(pl.rss_receipt('http://dart.fss.or.kr/api/link.jsp?rcpNo=20261204000101'), '20261204000101')
        for bad in ('https://dart.fss.or.kr/x?rcpNo=2026120400010', 'https://dart.fss.or.kr/x?rcpNo=202612040001011',
                    'https://dart.fss.or.kr/x', None):
            self.assertIsNone(pl.rss_receipt(bad))
        content = rss(ITEMS[:1]).replace(b'dsaf001/main.do', b'api/link.jsp')
        self.assertEqual(pl.collect(self.store, content, self.clock(), live=False)['added'], 1)

    def test_recovery_adds_missing_receipts_as_recovered(self):
        pl.collect(self.store, rss(ITEMS[:1]), self.clock(), live=False)
        self.store.rows("INSERT INTO gaps (detected_at, day, reason) VALUES (?, '2026-12-04', 'test')", (self.clock(),))
        listing = {'day': '2026-12-04', 'total': 2, 'pages': 1, 'requests': 1, 'rows': [
            {'receipt': '20261204000101', 'time': '10:00', 'market': '유', 'company': 'BNK금융지주',
             'title': '단일판매ㆍ공급계약체결', 'filer': 'BNK금융지주', 'date': '2026.12.04'},
            {'receipt': '20261204000199', 'time': '11:00', 'market': '유', 'company': 'BNK금융지주',
             'title': '단일판매ㆍ공급계약체결', 'filer': 'BNK금융지주', 'date': '2026.12.04'}]}
        out = pl.run_once(self.store, rules=self.rules, pinned=self.pinned, clock=self.clock,
                          list_reader=lambda day: listing)
        self.assertEqual(out['recover'][0]['added'], 1)
        row = self.store.rows("SELECT source, state FROM items WHERE receipt='20261204000199'")[0]
        self.assertEqual(row, {'source': 'recovered', 'state': 'body'})
        self.assertIsNotNone(self.store.rows('SELECT recovered_at FROM gaps')[0]['recovered_at'])
        self.assertEqual(pl.days_to_recover(self.store, self.clock()), [])

    def test_whole_day_check_after_1930_kst_on_weekdays_only(self):
        evening = datetime(2026, 12, 4, 10, 40, tzinfo=timezone.utc).timestamp()
        self.assertEqual(pl.days_to_recover(self.store, evening), ['2026-12-04'])
        saturday = datetime(2026, 12, 5, 10, 40, tzinfo=timezone.utc).timestamp()
        self.assertEqual(pl.days_to_recover(self.store, saturday), [])

    LISTING = {'day': '2026-12-04', 'total': 1, 'pages': 1, 'requests': 1, 'rows': [
        {'receipt': '20261204000199', 'time': '11:00', 'market': '유', 'company': 'BNK금융지주',
         'title': '단일판매ㆍ공급계약체결', 'filer': 'BNK금융지주', 'date': '2026.12.04'}]}

    def open_gap(self, at):
        self.store.rows("INSERT INTO gaps (detected_at, day, reason) VALUES (?, '2026-12-04', 'test')", (at,))

    def test_a_new_gap_on_a_day_already_recovered_is_recovered_again(self):
        afternoon = datetime(2026, 12, 4, 7, 40, tzinfo=timezone.utc).timestamp()   # 16:40 KST
        self.open_gap(afternoon)
        self.assertEqual(pl.recover_day(self.store, '2026-12-04', lambda d: self.LISTING, afternoon)['state'], 'done')
        later = afternoon + 70 * 60   # 17:50 KST, second gap on the same day
        self.assertEqual(pl.days_to_recover(self.store, later), [])
        self.open_gap(later)
        self.assertEqual(pl.days_to_recover(self.store, later), ['2026-12-04'])
        pl.recover_day(self.store, '2026-12-04', lambda d: self.LISTING, later)
        self.assertEqual(self.store.rows('SELECT COUNT(*) AS n FROM gaps WHERE recovered_at IS NULL')[0]['n'], 0)
        self.assertEqual(pl.days_to_recover(self.store, later), [])

    def test_whole_day_check_still_runs_after_an_earlier_gap_recovery(self):
        afternoon = datetime(2026, 12, 4, 7, 40, tzinfo=timezone.utc).timestamp()
        self.open_gap(afternoon)
        pl.recover_day(self.store, '2026-12-04', lambda d: self.LISTING, afternoon)
        self.assertEqual(self.store.rows('SELECT COUNT(*) AS n FROM day_checks')[0]['n'], 0)
        evening = datetime(2026, 12, 4, 10, 30, tzinfo=timezone.utc).timestamp()   # 19:30 KST
        self.assertEqual(pl.days_to_recover(self.store, evening), ['2026-12-04'])

    def test_whole_day_check_runs_once_per_day(self):
        evening = datetime(2026, 12, 4, 10, 30, tzinfo=timezone.utc).timestamp()
        pl.recover_day(self.store, '2026-12-04', lambda d: self.LISTING, evening)
        self.assertEqual(self.store.rows('SELECT day FROM day_checks'), [{'day': '2026-12-04'}])
        for minutes in (10, 20):
            self.assertEqual(pl.days_to_recover(self.store, evening + minutes * 60), [])
        next_evening = evening + 24 * 3600   # Saturday: no check
        self.assertEqual(pl.days_to_recover(self.store, next_evening), [])

    def test_a_late_recovery_of_a_past_day_counts_as_its_whole_day_check(self):
        afternoon = datetime(2026, 12, 4, 8, 50, tzinfo=timezone.utc).timestamp()   # 17:50 KST, left open
        self.open_gap(afternoon)
        night = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc).timestamp()   # 00:00 KST next day
        self.assertEqual(pl.days_to_recover(self.store, night), ['2026-12-04'])
        pl.recover_day(self.store, '2026-12-04', lambda d: self.LISTING, night)
        self.assertEqual(self.store.rows('SELECT day FROM day_checks'), [{'day': '2026-12-04'}])
        self.assertEqual(pl.days_to_recover(self.store, night), [])

    def test_failed_recovery_is_recorded_and_retried_later(self):
        def broken(day):
            raise vt.ReadError('http_500')
        self.assertEqual(pl.recover_day(self.store, '2026-12-04', broken, self.clock())['state'], 'failed')
        evening = datetime(2026, 12, 4, 10, 40, tzinfo=timezone.utc).timestamp()
        self.assertEqual(pl.days_to_recover(self.store, evening), ['2026-12-04'])

    def test_http_client_refuses_foreign_hosts_and_respects_cap_and_interval(self):
        clock = Clock()
        http = pl.Http(self.store, max_requests=1, clock=clock, sleep=clock.sleep)
        with self.assertRaises(vt.ReadError) as raised:
            http.get('https://example.com/')
        self.assertEqual(raised.exception.reason, 'foreign_host')
        http.count = 1
        with self.assertRaises(vt.ReadError) as raised:
            http.get(pl.RSS_URL)
        self.assertEqual(raised.exception.reason, 'request_cap')

    def test_a_redirect_target_is_logged_without_its_query(self):
        from urllib.error import HTTPError
        http = pl.Http(self.store, max_requests=5, clock=Clock(), sleep=lambda s: None)
        moved = HTTPError(pl.RSS_URL, 302, 'Found',
                          {'Location': 'https://dart.fss.or.kr/error/notice.do?rcpNo=1&key=x#frag'}, None)
        with patch.object(http.opener, 'open', side_effect=moved):
            self.assertEqual(http.get('https://dart.fss.or.kr/report/viewer.do?rcpNo=20261204000101')[0], 302)
        row = self.store.rows('SELECT status, location FROM gets')[0]
        self.assertEqual(row, {'status': 302, 'location': 'dart.fss.or.kr/error/notice.do'})
        self.assertIsNone(pl.redirect_path(None))
        self.assertEqual(pl.redirect_path('/dsaf001/main.do?rcpNo=1'), '/dsaf001/main.do')


class TimeTest(unittest.TestCase):
    def test_pacific_day_matches_the_time_zone_database(self):
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo('America/Los_Angeles')
        except Exception:
            self.skipTest('no time zone database here')
        start = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
        for hours in range(0, 2 * 366 * 24, 7):
            now = start + hours * 3600
            day, nxt = pl.pacific_day(now)
            local = datetime.fromtimestamp(now, zone)
            self.assertEqual(day, local.date().isoformat(), now)
            boundary = datetime.fromtimestamp(nxt, zone)
            self.assertEqual((boundary.hour, boundary.minute), (0, 0), now)
            self.assertEqual(boundary.date(), local.date() + (boundary.date() - local.date()))
            self.assertEqual((boundary.date() - local.date()).days, 1, now)


class PathAndKeyTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fake_temp = self.home / 'tmp'
        self.fake_temp.mkdir()

    def check(self, path):
        return pl.checked_db(path, temp_root=self.fake_temp)

    def test_database_path_rules(self):
        for name in ('analysis.sqlite3', 'dashboard_outbox.sqlite3', 'Analysis.sqlite3'):
            with self.assertRaises(ValueError):
                self.check(self.home / 'x' / name)
        with self.assertRaises(ValueError):
            self.check(self.fake_temp / 'parallel.sqlite3')
        with self.assertRaises(ValueError):
            pl.checked_db(Path(tempfile.gettempdir()) / 'parallel.sqlite3')
        v1 = self.home / 'v1'
        v1.mkdir()
        (v1 / 'analysis.sqlite3').write_bytes(b'')
        with self.assertRaises(ValueError):
            self.check(v1 / 'parallel.sqlite3')
        with self.assertRaises(ValueError):
            self.check(self.home / 'state' / 'invest-monitor' / 'parallel.sqlite3')
        with self.assertRaises(ValueError):
            self.check(self.home / 'x' / 'bad name.sqlite3')
        other = self.home / 'other'
        other.mkdir()
        with closing_db(other / 'parallel.sqlite3'):
            pass
        with self.assertRaises(ValueError):
            self.check(other / 'parallel.sqlite3')
        path, exists = self.check(self.home / 'own' / 'parallel.sqlite3')
        self.assertFalse(exists)

    def test_default_paths(self):
        if os.name == 'nt':
            self.assertEqual(pl.default_dir().parts[-2:], ('invest-monitor', 'dart011'))
        else:
            self.assertEqual(pl.default_dir().parts[-3:], ('.local', 'state', 'invest-monitor-v2'))
            self.assertEqual(pl.default_key_file().parts[-3:], ('.config', 'invest-monitor-v2', 'gemini.key'))

    def test_key_sources(self):
        self.assertEqual(pl.load_key('env', environ={pl.KEY_ENV: ' abc.DEF_1-2 '}), 'abc.DEF_1-2')
        for bad in ('', 'has space', 'x' * 600):
            with self.assertRaises(ValueError):
                pl.load_key('env', environ={pl.KEY_ENV: bad})
        with self.assertRaises(ValueError):
            pl.load_key('other')
        folder = self.home / 'keys'
        folder.mkdir()
        key = folder / 'gemini.key'
        with self.assertRaises(FileNotFoundError):
            pl.load_key('file', key_file=key)
        key.write_bytes(b'abc123\n')
        if os.name != 'nt':
            os.chmod(key, 0o644)
            with self.assertRaises(ValueError):
                pl.load_key('file', key_file=key)
            os.chmod(key, 0o600)
        self.assertEqual(pl.load_key('file', key_file=key), 'abc123')
        v1 = self.home / '.config' / 'invest-monitor'
        v1.mkdir(parents=True)
        (v1 / 'gemini.key').write_bytes(b'abc123')
        with self.assertRaises(ValueError):
            pl.load_key('file', key_file=v1 / 'gemini.key')

    def test_pins_refuse_a_changed_policy(self):
        self.assertEqual(pl.pins()['record']['policy_version'], 'dart008-policy-v3-provisional')
        with patch.object(pl, 'POLICY_FILE_SHA256', '0' * 64), self.assertRaises(ValueError):
            pl.pins()


class closing_db:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE t (x)')
            db.commit()
        return self

    def __exit__(self, *exc):
        return False


class SeparationTest(unittest.TestCase):
    def test_runner_imports_no_v1_runtime_and_no_windows_only_module(self):
        root = Path(__file__).resolve().parent.parent
        code = ("import sys, zoneinfo\nsys.modules['ctypes.wintypes'] = None\n"
                "sys.modules['tzdata'] = None\nzoneinfo.reset_tzpath(to=[])\n"   # no time zone database at all
                "import dart_v2.parallel as pl, dart_v2.parallel_report\n"
                "pl.pins(); pl.pacific_day(0)\n"
                "names = {m.split('.')[-1] for m in sys.modules}\n"
                "print(sorted(names & set(pl.FORBIDDEN_MODULES)))\n"
                "print(sorted(m for m in sys.modules if m.startswith('dart_monitor')))\n")
        out = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', code], cwd=root, capture_output=True,
                             text=True, encoding='utf-8', timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        forbidden, v1 = out.stdout.splitlines()
        self.assertEqual(forbidden, '[]')
        self.assertEqual(v1, '[]')   # v1 filter modules load only when V1Rules is built

    def test_v1_rules_load_only_pure_filter_modules(self):
        root = Path(__file__).resolve().parent.parent
        code = ("import sys\nimport dart_v2.parallel as pl\npl.V1Rules()\n"
                "print(sorted(m for m in sys.modules if m.startswith('dart_monitor') or m in pl.FORBIDDEN_MODULES))\n")
        out = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', code], cwd=root, capture_output=True,
                             text=True, encoding='utf-8', timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout.strip().replace("'", '"')),
                         ['dart_monitor', 'dart_monitor.disclosure_filters', 'dart_monitor.disclosure_targets'])


class CliTest(Base):
    def test_cli_replay_dry_run_status_stop_and_smoke_limits(self):
        rss_file = self.home / 'rss.xml'
        rss_file.write_bytes(rss(ITEMS))
        bodies = self.home / 'bodies.json'
        bodies.write_text(json.dumps(BODIES, ensure_ascii=False), encoding='utf-8')
        db = str(self.home / 'cli' / 'parallel.sqlite3')
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(pl.main(['--db', db, 'run-once', '--rss', str(rss_file), '--bodies', str(bodies),
                                      '--dry-run']), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result['mode'], 'dry-run')
        self.assertEqual(result['states']['summary'], 3)   # the long body waits at the summary step too
        with redirect_stdout(StringIO()) as out:
            pl.main(['--db', db, 'stop', '--reason', 'test'])
            pl.main(['--db', db, 'status'])
        self.assertIn('"reason": "test"', out.getvalue())
        with self.assertRaises(SystemExit), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            pl.main(['--db', db, 'run-once', '--rss', str(rss_file)])            # no key source and no --dry-run
        with self.assertRaises(SystemExit), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            pl.main(['--db', db, 'smoke', '--cases', '6', '--key-source', 'env'])
        with self.assertRaises(SystemExit), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            pl.main(['--db', str(self.fake_temp / 'parallel.sqlite3'), 'status'])

    def test_cli_never_prints_the_key(self):
        key = 'SECRETkey123'
        db = str(self.home / 'cli' / 'smoke-011b.sqlite3')
        def fake_transport(k):
            self.assertEqual(k, key)
            return lambda url, body: flash_reply() if url == ENDPOINTS[FLASH] else Response(
                200, {}, mock_decision('normal'))
        with patch.dict(os.environ, {pl.KEY_ENV: key}), patch.object(pl, '_transport_for', fake_transport), \
                patch.object(pl.time, 'sleep'), redirect_stdout(StringIO()) as out:
            code = pl.main(['--db', db, 'smoke', '--cases', '1', '--key-source', 'env'])
        self.assertEqual(code, 0)
        self.assertNotIn(key, out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result['ai'], {'summary:summarized': 1, 'decision:answered': 1})


if __name__ == '__main__':
    unittest.main()
