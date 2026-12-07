"""DART-011B comparison report and local contract export (synthetic v1 copy, mock Gemini)."""
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from . import parallel as pl
from . import parallel_report as pr
from . import correction_link as cl
from .test_correction_link import fam, v
from .test_parallel import BODIES, ITEMS, Base

V1_TEXT = 'V1메시지본문표식'


def v1_copy(path, rows):
    """rows: receipt -> (job state, decision, importance) or ('discovery', state, reason)."""
    with closing(sqlite3.connect(path)) as db:
        db.executescript('''CREATE TABLE jobs(id TEXT PRIMARY KEY, source TEXT, payload TEXT, state TEXT, created REAL,
                due REAL, attempts INTEGER DEFAULT 0, result TEXT, reason TEXT);
            CREATE TABLE discoveries(id TEXT, company TEXT, payload TEXT, state TEXT DEFAULT 'pending', reason TEXT,
                PRIMARY KEY(id,company));
            CREATE TABLE outputs(job TEXT, destination TEXT, payload TEXT, state TEXT, attempts INTEGER, due REAL,
                reason TEXT, PRIMARY KEY(job,destination));''')
        for receipt, row in rows.items():
            key = f'dart:{receipt}'
            if row[0] == 'discovery':
                db.execute('INSERT INTO discoveries VALUES (?,?,?,?,?)', (key, 'x', '{}', row[1], row[2]))
                continue
            state, decision, importance = row
            result = {'decision': decision, 'importance': importance, 'content': f'요약 {receipt}\nIMPORTANCE: x'}
            db.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?)',
                       (key, 'dart', '{}', state, 0, 0, 1, json.dumps(result, ensure_ascii=False), None))
            db.execute('INSERT INTO outputs VALUES (?,?,?,?,?,?,?)', (key, 'telegram', V1_TEXT, 'sent', 1, 0, None))
        db.execute("INSERT INTO jobs VALUES ('news:1','news','{}','complete',0,0,1,?,NULL)", (json.dumps({'content': V1_TEXT}),))
        db.commit()


class ReportTest(Base):
    def setUp(self):
        super().setUp()
        self.run_once()
        self.copy = self.home / 'v1' / 'analysis-copy.sqlite3'
        self.copy.parent.mkdir()
        v1_copy(self.copy, {
            '20261204000101': ('complete', 'SEND', 'high'),        # v2 normal  -> risk 2
            '20261204000104': ('complete', 'NO_SEND', None),       # v2 critical (correction) -> risk 1
            '20261204000105': ('complete', 'SEND', 'normal'),      # v2 normal from the front part
            '20261204000102': ('discovery', 'excluded', 'earnings_rule'),
            '20261204000199': ('hold', None, None),                # v1 only, unavailable
            '20261130000001': ('complete', 'SEND', 'high'),        # outside the v2 days
        })

    def test_mapping(self):
        self.assertEqual(pr.v1_grade(None, {'state': 'complete', 'result': '{"decision": "SEND", "importance": "high"}'}),
                         ('critical', None))
        self.assertEqual(pr.v1_grade(None, {'state': 'complete', 'result': '{"decision": "SEND"}'}),
                         ('normal', 'score_mode'))
        self.assertEqual(pr.v1_grade(None, {'state': 'complete', 'result': '{"decision": "NO_SEND"}'}), ('exclude', None))
        self.assertEqual(pr.v1_grade(None, {'state': 'hold', 'result': None}), ('v1_unavailable', 'hold'))
        self.assertEqual(pr.v1_grade(None, {'state': 'excluded', 'result': None, 'reason': 'r'}), ('pre_excluded', 'r'))
        self.assertEqual(pr.v1_grade({'state': 'excluded', 'reason': 'r'}, None), ('pre_excluded', 'r'))
        self.assertEqual(pr.v1_grade(None, None), ('v1_absent', None))
        self.assertEqual([pr.risk('critical', 'exclude'), pr.risk('normal', 'critical'), pr.risk('exclude', 'normal'),
                          pr.risk('normal', 'normal')], [1, 2, 3, None])

    def test_report_numbers_order_and_files(self):
        before = hashlib.sha256(self.copy.read_bytes()).hexdigest()
        out = pr.build_report(self.store, self.copy, self.home / 'report', seed=7, now=self.clock())
        self.assertEqual(hashlib.sha256(self.copy.read_bytes()).hexdigest(), before)
        stats = out['stats']
        self.assertEqual(stats['both_graded'], 2)              # the front-part body is counted on its own
        self.assertEqual({k: stats['input_truncated'][k] for k in ('count', 'both_graded', 'agreement')},
                         {'count': 1, 'both_graded': 1, 'agreement': 1})
        self.assertEqual(stats['input_truncated']['input_chars']['count'], 1)
        self.assertEqual(stats['agreement'], 0)
        self.assertEqual(stats['v2_review'], 0)
        self.assertEqual(stats['long_input'], 0)
        self.assertEqual(stats['corrections'], 1)
        self.assertEqual(stats['disagreements_by_risk'], {1: 1, 2: 1})
        self.assertEqual(stats['confusion_v1_rows_v2_columns']['critical']['normal'], 1)
        self.assertEqual(stats['v1_labels']['v1_unavailable'], 1)
        self.assertEqual(stats['correction_rule']['cases'], 1)
        self.assertEqual(stats['correction_rule']['review_with_rule'], 1)
        self.assertFalse(stats['critical_candidates_enough'])
        self.assertEqual([r['receipt'] for r in out['judging']], ['20261204000104', '20261204000101'])
        report = self.home / 'report'
        self.assertEqual(sorted(p.name for p in report.iterdir()),
                         ['SHA256SUMS.txt', 'judging.csv', 'report.json', 'report.md'])
        for name in ('report.json', 'report.md', 'judging.csv'):
            text = (report / name).read_text(encoding='utf-8')
            self.assertNotIn(V1_TEXT, text)
            self.assertNotIn('20261130000001', text)
        sums = dict(reversed(line.split('  ')) for line in (report / 'SHA256SUMS.txt').read_text().splitlines())
        self.assertEqual(sums['report.md'], hashlib.sha256((report / 'report.md').read_bytes()).hexdigest())

    def test_front_part_reads_and_too_large_bodies_are_shown(self):
        with self.store.db() as db:   # DART-011H: the long body's rest was not read; one body was too large
            db.execute("UPDATE summaries SET input_complete=0 WHERE receipt='20261204000105'")
        pl.grade_review(self.store, '20261204000101', 'body_too_large', self.clock(), self.pinned)
        out = pr.build_report(self.store, self.copy, self.home / 'report', seed=7, now=self.clock())
        stats = out['stats']
        self.assertEqual((stats['body_too_large'], stats['v2_review_by_reason']), (1, {'body_too_large': 1}))
        self.assertEqual(stats['input_truncated']['read_partially'], 1)
        self.assertEqual(stats['input_truncated']['input_chars'], {'count': 0})   # whole length unknown
        self.assertEqual(stats['input_truncated']['sent_chars']['count'], 1)
        rows = json.loads((self.home / 'report' / 'report.json').read_text(encoding='utf-8'))['rows']
        row = next(r for r in rows if r['receipt'] == '20261204000105')
        self.assertTrue(row['read_partially'] and row['input_truncated'])
        md = (self.home / 'report' / 'report.md').read_text(encoding='utf-8')
        self.assertIn('본문 과대(body_too_large) 1건', md)
        self.assertIn('전체 길이 모름 1건', md)

    def test_judging_selection_is_reproducible_and_capped(self):
        rows = [{'receipt': f'2026120400{i:04d}', 'risk': 3} for i in range(40)]
        rows += [{'receipt': '20261204009991', 'risk': 1}, {'receipt': '20261204009992', 'risk': 2}]
        first = pr.select_judging(rows, [], seed=11)
        self.assertEqual(len(first), 20)
        self.assertEqual([r['receipt'] for r in first[:2]], ['20261204009991', '20261204009992'])
        self.assertEqual(first, pr.select_judging(rows, [], seed=11))
        self.assertNotEqual(first, pr.select_judging(rows, [], seed=12))

    def test_judgments_form(self):
        out = pr.build_report(self.store, self.copy, self.home / 'report', seed=7, now=self.clock())
        text = (self.home / 'report' / 'judging.csv').read_text(encoding='utf-8')
        lines = text.splitlines()
        lines[1] += '중요'
        self.assertEqual(pr.load_judgments('\n'.join(lines)), {out['judging'][0]['receipt']: 'critical'})
        lines[1] = lines[1][:-2] + '아마'
        with self.assertRaises(ValueError):
            pr.load_judgments('\n'.join(lines))

    def test_v1_copy_is_read_only_and_live_names_are_refused(self):
        with closing(pr.open_copy(self.copy)) as db, self.assertRaises(sqlite3.OperationalError):
            db.execute("INSERT INTO jobs (id) VALUES ('x')")
        with self.assertRaises(ValueError):
            pr.open_copy(self.home / 'v1' / 'analysis.sqlite3')
        with self.assertRaises(FileNotFoundError):
            pr.open_copy(self.home / 'v1' / 'missing.sqlite3')

    def test_contract_export_is_local_and_has_no_dashboard_key(self):
        manifest = pr.export_contract(self.store, self.home / 'export', self.clock())
        self.assertEqual(manifest['transport'], 'none (local files only)')
        self.assertEqual(manifest['counts']['disclosure_document'], 3)
        self.assertEqual(manifest['counts']['disclosure_analysis'], 3)
        data = (self.home / 'export' / 'records.jsonl').read_text(encoding='utf-8')
        self.assertNotIn('"dart:2026', data)
        self.assertEqual(manifest['files']['records.jsonl'],
                         hashlib.sha256((self.home / 'export' / 'records.jsonl').read_bytes()).hexdigest())
        again = pr.export_contract(self.store, self.home / 'export2', self.clock())
        self.assertEqual(again['files'], manifest['files'])


class RelationExportTest(Base):
    def test_confirmed_correction_is_exported_with_its_evidence(self):
        c, o = '20261204000104', '20261120000050'
        family = fam(v(c, True, '타법인주식및출자증권취득결정'), v(o, False, '타법인주식및출자증권취득결정'))
        plain = pl.fixed_reader(BODIES)

        def reader(receipt):
            doc = plain(receipt)
            if receipt == c:
                doc.update(family=family, family_evidence={'url': pl.vt.main_url(c), 'html_sha256': '1' * 64})
            return doc
        family_reads = []

        def family_reader(receipt):
            family_reads.append(receipt)
            return family, {'url': pl.vt.main_url(receipt), 'html_sha256': '2' * 64}
        self.run_once([ITEMS[3]], reader=reader, family_reader=family_reader)
        self.assertEqual(family_reads, [o])
        relation = self.store.rows('SELECT * FROM relations')[0]
        self.assertEqual((relation['status'], relation['original']), ('confirmed', o))
        manifest = pr.export_contract(self.store, self.home / 'export', self.clock())
        self.assertEqual(manifest['counts'].get('disclosure_relation'), 1)
        records = [json.loads(x) for x in (self.home / 'export' / 'records.jsonl').read_text(encoding='utf-8').splitlines()]
        payload = next(r for r in records if r['record_type'] == 'disclosure_relation')['payload']
        self.assertEqual(payload['corrects_document_id'], o)
        self.assertEqual([e['html_sha256'] for e in payload['evidence']], ['1' * 64, '2' * 64])
        self.assertEqual(payload['evidence'][0]['element'], cl.ELEMENT)


del Base


if __name__ == '__main__':
    import unittest
    unittest.main()
