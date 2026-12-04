import json
import sqlite3
from contextlib import closing
from xml.etree import ElementTree

from . import test_replay
from .earnings import CONSOLIDATED, OPERATING
from .replay import APPLICATION_ID, RSS_CREATOR, SCHEMA, read_rss


FIXTURES = test_replay.RSS.parent
RSS_A = test_replay.RSS
RSS_B = FIXTURES / 'earnings_rss_b.xml'
TARGETS = FIXTURES / 'earnings_targets.json'
RECEIPT = '20990101000001'


class EarningsTest(test_replay.OfflineTestCase):
    def ingest(self, rss, *, targets=TARGETS, expected=0):
        return self.run_cli('replay', '--rss', rss, '--db', self.db, '--targets', targets, expected=expected)

    def state(self):
        return self.run_cli('inspect-earnings', '--db', self.db)

    def sql(self, sql):
        with closing(sqlite3.connect(self.db)) as db, db:
            return db.execute(sql).fetchall()

    def make_rss(self, cases):
        root = ElementTree.Element('rss', version='2.0')
        channel = ElementTree.SubElement(root, 'channel')
        for n, (title, creator, link_ok) in enumerate(cases, start=1):
            item = ElementTree.SubElement(channel, 'item')
            ElementTree.SubElement(item, 'title').text = title
            if creator is not None:
                ElementTree.SubElement(item, RSS_CREATOR).text = creator
            host = 'dart.fss.or.kr' if link_ok else 'example.invalid'
            ElementTree.SubElement(item, 'link').text = f'https://{host}/dsaf001/main.do?rcpNo=20990201{n:06}'
            ElementTree.SubElement(item, 'pubDate').text = '2099-02-01 10:11:00'
        path = self.base / 'matrix.xml'
        ElementTree.ElementTree(root).write(path, encoding='utf-8')
        return path

    def test_fixed_title_identity_and_direct_submission_matrix(self):
        ok = 'direct_preliminary_earnings'
        target = 'target_unconfirmed'
        direct = 'direct_submission_unconfirmed'
        rows = [
            (f'(코스피) 샘플전자 - {CONSOLIDATED}', '샘플전자', True, ok),
            (f'샘플전자 - {OPERATING}', '샘플전자', True, ok),
            (f'[기재정정] 샘플전자 - {CONSOLIDATED}', '샘플전자', True, ok),
            (f'샘플전자 - [첨부 정정] {CONSOLIDATED}', '샘플전자', True, ok),
            (f'샘플전자 - [기재정정] {OPERATING}', '샘플전자', True, ok),
            (f'[첨부정정] 샘플전자 - {OPERATING}', '샘플전자', True, ok),
            ('Sample Electronics \n — \n 연결재무제표 기준 영업\n（잠정）실적 (공정공시)', '샘플 전자', True, ok),
            (f'종목코드:000001 - {OPERATING}', 'DART 기업코드:00000001', True, ok),
            (f'표본지주 - {CONSOLIDATED} (자회사의 주요경영사항)', '표본지주', True, 'subsidiary_notice'),
            (f'표본지주 - [종속회사] {OPERATING}', '표본지주', True, 'subsidiary_notice'),
            (f'샘플전자 - {OPERATING}', '유가증권시장', True, direct),
            (f'샘플전자 - {OPERATING}', '표본지주', True, direct),
            (f'샘플전자 - {OPERATING}', None, True, direct),
            (f'샘플전자우 - {OPERATING}', '샘플전자우', True, target),
            (f'샘플전자 (종목코드:000002) - {OPERATING}', '샘플전자', True, target),
            (f'샘플전자 - {OPERATING}', '샘플전자', False, 'receipt_unconfirmed'),
            (OPERATING, '샘플전자', True, target),
            (f'[기재정정] 샘플전자 - [첨부정정] {OPERATING}', '샘플전자', True, 'ambiguous_correction'),
        ]
        for other in ('영업실적등에대한전망(공정공시)', '결산실적공시예고',
                      '매출액 또는 손익구조 30% 이상 변경', '사업보고서', '반기보고서', '분기보고서',
                      f'{OPERATING} 참고자료'):
            rows.append((f'샘플전자 - {other}', '샘플전자', True, 'other_disclosure_type'))
        rss = self.make_rss([row[:3] for row in rows])
        self.assertEqual(self.ingest(rss)['earnings'], {'queued': 8, 'held': 10, 'general': 7})
        data = self.state()
        self.assertEqual([r['reason'] for r in data['inputs']], [row[3] for row in rows])
        self.assertEqual([r['correction_kind'] for r in data['queue']],
                         [None, None, '기재정정', '첨부정정', '기재정정', '첨부정정', None, None])
        self.assertEqual(len({r['receipt_no'] for r in data['queue']}), 8)
        self.assertEqual(data['queue'][0]['statement_basis'], 'consolidated')
        self.assertIsNone(data['queue'][1]['statement_basis'])
        self.assertTrue(all(r['state'] == 'pending' and r['company_id'] == 'fixture-a' for r in data['queue']))
        self.assertTrue(all(r['original_receipt_no'] is None for r in data['queue']))
        self.assertTrue(all(r['collected_at'].endswith('+00:00') and
                            r['published_at_original'] == '2099-02-01 10:11:00' for r in data['queue']))
        self.assertEqual(self.ingest(rss)['inserted'], 0)
        self.assertEqual(len(self.state()['queue']), 8)

    def test_ambiguous_alias_does_not_route(self):
        companies = json.loads(TARGETS.read_text(encoding='utf-8'))
        companies[1]['aliases'].append('Sample Electronics')
        path = self.base / 'ambiguous.json'
        path.write_text(json.dumps(companies), encoding='utf-8')
        rss = self.make_rss([(f'Sample Electronics - {OPERATING}', '샘플전자', True)])
        self.assertEqual(self.ingest(rss, targets=path)['earnings']['held'], 1)
        self.assertEqual(self.state()['inputs'][0]['reason'], 'target_unconfirmed')

    def test_can_route_existing_dart_002_inputs_without_inventing_collected_at(self):
        self.root.mkdir()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(f'PRAGMA application_id = {APPLICATION_ID}')
            db.execute(SCHEMA)
            db.executemany('INSERT INTO rss_items VALUES (?, ?, ?, ?, ?, ?)', read_rss(RSS_A))
        self.assertEqual(len(self.state()['inputs']), 3)
        self.assertEqual(self.ingest(RSS_B)['earnings']['queued'], 1)
        row, = self.state()['queue']
        self.assertEqual(row['receipt_no'], RECEIPT)
        self.assertIsNone(row['collected_at'])

    def test_queue_write_failure_then_restart_with_b_only(self):
        self.ingest(RSS_B)
        self.sql('''CREATE TRIGGER fail_queue BEFORE INSERT ON preliminary_earnings BEGIN
            SELECT RAISE(ABORT, 'injected queue write failure'); END''')
        a = self.base / 'rss_a.xml'
        a.write_bytes(RSS_A.read_bytes())
        self.assertIn('injected queue write failure', self.ingest(a, expected=2))
        before = self.state()
        original = next(row for row in before['inputs'] if row['receipt_no'] == RECEIPT)
        self.assertEqual(original['state'], 'pending')
        self.assertEqual(len(before['inputs']), 4)
        self.assertEqual(len(before['queue']), 0)
        a.unlink()
        self.assertNotIn(RECEIPT, RSS_B.read_text(encoding='utf-8'))
        self.sql('DROP TRIGGER fail_queue')
        recovered = self.ingest(RSS_B)
        self.assertEqual(recovered['inserted'], 0)
        self.assertEqual(recovered['earnings']['queued'], 1)
        after = self.state()
        self.assertEqual(len(after['queue']), 1)
        row = after['queue'][0]
        for field in ('receipt_no', 'title_original', 'creator_original', 'link_original',
                      'published_at_original', 'collected_at'):
            self.assertEqual(row[field], original[field])
        self.assertEqual(self.ingest(RSS_B)['earnings']['queued'], 0)
        self.assertEqual(len(self.state()['queue']), 1)

    def test_queue_insert_rolls_back_when_routing_completion_fails(self):
        self.ingest(RSS_B)
        self.sql('''CREATE TRIGGER fail_decision BEFORE INSERT ON earnings_routing
            WHEN NEW.state = 'queued' BEGIN SELECT RAISE(ABORT, 'injected decision write failure'); END''')
        self.assertIn('injected decision write failure', self.ingest(RSS_A, expected=2))
        data = self.state()
        self.assertEqual(len(data['queue']), 0)
        self.assertEqual(sum(row['state'] == 'pending' for row in data['inputs']), 3)
        self.sql('DROP TRIGGER fail_decision')
        self.assertEqual(self.ingest(RSS_B)['earnings']['queued'], 1)

    def test_raw_storage_failure_has_no_input_or_completion_for_a(self):
        self.ingest(RSS_B)
        self.sql('''CREATE TRIGGER fail_capture BEFORE INSERT ON rss_capture
            WHEN NEW.item_key = 'dart:20990101000002'
            BEGIN SELECT RAISE(ABORT, 'injected input write failure'); END''')
        self.assertIn('injected input write failure', self.ingest(RSS_A, expected=2))
        self.sql('DROP TRIGGER fail_capture')
        self.assertEqual(self.ingest(RSS_B)['earnings']['queued'], 0)
        self.assertEqual([r['receipt_no'] for r in self.state()['inputs']], ['20990102000001'])
        self.assertEqual(self.state()['queue'], [])
        self.assertEqual(self.ingest(RSS_A)['earnings']['queued'], 1)

    def test_conflicting_payload_is_visible_without_changing_original(self):
        self.ingest(RSS_A)
        altered = self.base / 'altered.xml'
        altered.write_text(RSS_A.read_text(encoding='utf-8').replace('샘플전자 - 연결재무제표 기준',
                                                                     '표본지주 - 연결재무제표 기준'), encoding='utf-8')
        self.assertEqual(self.ingest(altered)['conflicts'], 1)
        self.assertEqual(self.ingest(altered)['conflicts'], 1)
        data = self.state()
        self.assertEqual(data['conflicts'], 1)
        self.assertEqual(data['queue'][0]['company_id'], 'fixture-a')
        variant, = self.sql('SELECT variant FROM rss_conflicts')[0]
        self.assertIn('표본지주', json.loads(variant)[1])
