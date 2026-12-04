import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from .replay import receipt_number


WORKTREE = Path(__file__).resolve().parents[1]
RSS = WORKTREE / 'dart_v2' / 'fixtures' / 'sample_rss.xml'
OFFLINE = '''
import os
import runpy
import sys

def block(event, args):
    roots = {'pipeline_runtime', 'ai_pipeline', 'ai_worker', 'dashboard_outbox',
             'dashboard_sender', 'dart_monitor', 'news_monitor', 'requests'}
    if event.startswith('socket.'):
        print('OFFLINE GUARD: network blocked', file=sys.stderr)
        raise RuntimeError('network blocked in offline replay test')
    if event == 'import' and args[0].split('.')[0] in roots:
        print('OFFLINE GUARD: operating module blocked', file=sys.stderr)
        raise RuntimeError('operating module blocked in offline replay test')

sys.addaudithook(block)
if sys.argv[1:] == ['guard-probe']:
    import socket
    socket.socket()
else:
    sys.path.insert(0, os.getcwd())
    runpy.run_module('dart_v2', run_name='__main__', alter_sys=True)
'''


class OfflineTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / 'invest-monitor-dart-v2'
        self.db = self.root / 'test.sqlite3'
        self.env = dict(os.environ, TMP=self.base.as_posix(), TEMP=self.base.as_posix(),
                        TMPDIR=self.base.as_posix(), MONITOR_PIPELINE_SETTINGS=str(self.base / 'missing.json'))

    def run_cli(self, *args, expected=0):
        result = subprocess.run([sys.executable, '-I', '-X', 'utf8', '-B', '-c', OFFLINE, *map(str, args)],
                                cwd=WORKTREE, env=self.env, capture_output=True, text=True,
                                encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, expected, result.stderr)
        if args != ('guard-probe',):
            self.assertNotIn('OFFLINE GUARD:', result.stderr)
        return json.loads(result.stdout) if expected == 0 else result.stderr


class ReplayTest(OfflineTestCase):
    def ingest(self, rss=RSS, db=None, **kwargs):
        return self.run_cli('replay', '--rss', rss, '--db', db or self.db, **kwargs)

    def test_prefilter_fields_replay_and_new_process(self):
        first = self.ingest()
        self.assertEqual((first['read'], first['inserted'], first['duplicates'], first['total']), (3, 3, 0, 3))
        repeat = self.ingest()
        self.assertEqual((repeat['read'], repeat['inserted'], repeat['duplicates'], repeat['total']), (3, 0, 3, 3))
        items = self.run_cli('inspect', '--db', self.db)['items']
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0], {
            'item_key': 'dart:20990101000001', 'receipt_no': '20990101000001',
            'title_original': '(코스피) 샘플전자 - 연결재무제표 기준 영업(잠정)실적(공정공시)',
            'creator_original': '샘플전자',
            'link_original': 'https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20990101000001',
            'published_at_original': 'Thu, 01 Jan 2099 09:01:02 +0900',
        })
        self.assertEqual(items[1]['title_original'], '샘플전자 - 결산실적공시예고')
        self.assertEqual(items[1]['creator_original'], ' 유가증권시장 ')
        self.assertEqual(items[1]['link_original'],
                         'https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20990101000002&src=fixture')
        self.assertEqual(items[1]['published_at_original'], '2099-01-01 09:05:00')
        self.assertEqual(items[2]['title_original'], '목록 밖 기업 -\n [기재정정] 샘플 보고서')
        self.assertEqual(items[2]['creator_original'], '다른 제출인')
        self.assertIsNone(items[2]['receipt_no'])
        self.assertIsNone(items[2]['published_at_original'])
        self.assertTrue(items[2]['item_key'].startswith('rss:'))

    def test_distinct_receipts_keep_correction_and_preserve_first_seen(self):
        self.ingest()
        rss = self.base / 'correction.xml'
        new = RSS.read_text(encoding='utf-8').replace(
            '20990101000001', '20990101000004').replace('(코스피) 샘플전자', '[기재정정] 샘플전자')
        rss.write_text(new.replace('결산실적공시예고', '다른 제목'), encoding='utf-8')
        batch = self.ingest(rss)
        self.assertEqual((batch['inserted'], batch['duplicates'], batch['conflicts'], batch['total']), (1, 1, 1, 4))
        items = self.run_cli('inspect', '--db', self.db)['items']
        self.assertEqual(items[1]['title_original'], '샘플전자 - 결산실적공시예고')
        self.assertEqual(items[3]['receipt_no'], '20990101000004')
        self.assertTrue(items[3]['title_original'].startswith('[기재정정]'))

    def test_malformed_or_non_rss_xml_leaves_no_database(self):
        rss = self.base / 'bad.xml'
        for data in ('<rss><channel><item>', '<html/>'):
            with self.subTest(data=data):
                rss.write_text(data, encoding='utf-8')
                self.assertIn('Invalid RSS', self.ingest(rss, expected=2))
                self.assertFalse(self.root.exists())

    def test_outside_and_operating_path_surrogates_refused(self):
        outside = self.base / 'outside.sqlite3'
        self.assertIn('must be directly inside', self.ingest(db=outside, expected=2))
        self.assertIn('must be directly inside',
                      self.ingest(db=self.root / '..' / 'traversal.sqlite3', expected=2))
        self.assertFalse(outside.exists())
        self.assertFalse((self.base / 'traversal.sqlite3').exists())
        self.assertFalse(self.root.exists())
        for name in ('analysis.sqlite3', 'dashboard_outbox.sqlite3'):
            target = self.base / name
            target.write_bytes(b'operating database surrogate')
            self.assertIn('Operating database name', self.ingest(db=target, expected=2))
            self.assertIn('Operating database name', self.ingest(db=self.root / name, expected=2))
            self.assertEqual(target.read_bytes(), b'operating database surrogate')
            self.assertFalse(self.root.exists())

    def test_existing_unrelated_database_is_unchanged(self):
        self.root.mkdir()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE unrelated (data TEXT)')
        digest = hashlib.sha256(self.db.read_bytes()).digest()
        self.assertIn('not a DART v2 test database', self.ingest(expected=2))
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).digest(), digest)

    def test_hardlinked_database_and_sidecar_are_refused(self):
        self.root.mkdir()
        outside = self.base / 'other.sqlite3'
        outside.write_bytes(b'outside file')
        for name in (self.db.name, self.db.name + '-journal'):
            with self.subTest(name=name):
                candidate = self.root / name
                os.link(outside, candidate)
                self.assertIn('Unsafe test path', self.ingest(expected=2))
                self.assertEqual(outside.read_bytes(), b'outside file')
                candidate.unlink()

    def test_inspect_without_database_does_not_create_one(self):
        self.assertIn('Test database does not exist', self.run_cli('inspect', '--db', self.db, expected=2))
        self.assertFalse(self.root.exists())

    def test_receipt_requires_unambiguous_official_link(self):
        base = 'https://dart.fss.or.kr/dsaf001/main.do'
        for query in ('rcpNo=1', 'rcpNo=20990101000001&rcpNo=20990101000002'):
            self.assertIsNone(receipt_number(f'{base}?{query}'))
        self.assertIsNone(receipt_number('https://dart.fss.or.kr.example.invalid/dsaf001/main.do?rcpNo=20990101000001'))

    def test_offline_guard_rejects_socket_creation(self):
        self.assertIn('OFFLINE GUARD: network blocked', self.run_cli('guard-probe', expected=1))
