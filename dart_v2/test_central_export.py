import copy
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path

from dart_v2 import central_export as ce
from dart_v2 import correction_link as cl
from dart_v2 import grade_engine as ge

WORKTREE = Path(__file__).resolve().parents[1]
NOW = '2026-12-06T00:00:00Z'
V1_ROOTS = ('pipeline_runtime', 'ai_pipeline', 'ai_worker', 'dashboard_outbox', 'dashboard_sender',
            'dart_monitor', 'news_monitor', 'requests', 'deploy_pi', 'operations_report')
GUARD = '''
import json, sys, tempfile
ROOTS = set(sys.argv[1].split(','))

def block(event, args):
    if event.startswith('socket.'):
        raise RuntimeError('network blocked')
    if event == 'import' and args[0].split('.')[0] in ROOTS:
        raise RuntimeError('operating module blocked: ' + args[0])

sys.addaudithook(block)
sys.path.insert(0, sys.argv[2])
from dart_v2 import central_export as ce
with tempfile.TemporaryDirectory() as d:
    m = ce.export(d, ce.load_inputs(), now_utc='2026-12-06T00:00:00Z')
print(json.dumps({'counts': m['counts'], 'v1': sorted(n for n in sys.modules if n.split('.')[0] in ROOTS)}))
'''


class ExportCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = ce.load_inputs()
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.dir = Path(temp.name)
        cls.manifest = ce.export(cls.dir / 'a', cls.inputs, now_utc=NOW)
        cls.records = ce.read_export(cls.dir / 'a')
        cls.flat = [r for rs in cls.records.values() for r in rs]

    def analysis(self, receipt):
        return next(r for r in self.records['disclosure_analysis'] if r['producer_record_id'] == f'{receipt}:analysis')


class CountsTest(ExportCase):
    def test_counts(self):
        self.assertEqual(self.manifest['counts'], {'disclosure_document': 65, 'disclosure_relation': 11,
                                                   'disclosure_analysis': 54, 'earnings_queue_item': 1})
        docs = Counter(r['payload']['kind'] for r in self.records['disclosure_document'])
        self.assertEqual(docs, {'original': 54, 'correction': 11})

    def test_final_grades_follow_engine_policy_v2(self):
        grades = Counter(r['payload']['final_grade'] for r in self.records['disclosure_analysis'])
        self.assertEqual(grades['review'], 14)  # DART-008B replay: B 8 + C 6
        for (_, receipt), (item, _, _) in self.inputs['engine_items'].items():
            result = ge.evaluate(item, self.inputs['policy'])
            self.assertEqual(self.analysis(receipt)['payload']['final_grade'], result.final_grade)

    def test_read_export_rejects_tampering(self):
        target = self.dir / 'tampered'
        ce.export(target, self.inputs, now_utc=NOW)
        path = target / 'disclosure_relation.jsonl'
        path.write_bytes(path.read_bytes().replace(b'"revision":1', b'"revision":2', 1))
        with self.assertRaises(ce.ContractError):
            ce.read_export(target)


class C1TransportKeysTest(ExportCase):
    def test_dart_keys_are_one_to_one_with_documents(self):
        keys = self.manifest['transport_keys']
        receipts = sorted(r['producer_record_id'] for r in self.records['disclosure_document'])
        self.assertEqual([k['receipt_no'] for k in keys], receipts)
        self.assertEqual([k['dashboard_event_id'] for k in keys], [f'dart:{r}' for r in receipts])
        self.assertEqual(len({k['dashboard_event_id'] for k in keys}), len(keys))

    def test_dart_keys_are_not_the_central_idempotency_key(self):
        self.assertEqual(self.manifest['identity'], ['producer', 'record_type', 'producer_record_id', 'revision'])
        ids = {r['producer_record_id'] for r in self.flat}
        self.assertFalse(any(k['dashboard_event_id'] in ids for k in self.manifest['transport_keys']))
        self.assertFalse(any(str(r['producer_record_id']).startswith('dart:') for r in self.flat))


class C2DashboardConflictTest(ExportCase):
    """SIMULATED. The dashboard D1 schema and triggers are not in this repository, so the rule written in
    DASHBOARD_HANDOFF.md (event_id is the primary key; same id + same payload = duplicate, same id + other
    payload = 409) is reproduced in an isolated in-memory SQLite."""

    MODE = 'simulated'

    @staticmethod
    def receiver():
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE events (event_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL)')

        def receive(event_id, payload):
            body = json.dumps(payload, sort_keys=True)
            row = db.execute('SELECT payload_json FROM events WHERE event_id = ?', (event_id,)).fetchone()
            if row is None:
                db.execute('INSERT INTO events VALUES (?, ?)', (event_id, body))
                return 201
            return 200 if row[0] == body else 409
        return db, receive

    def test_same_key_other_payload_is_409(self):
        db, receive = self.receiver()
        with closing(db):
            analysis = self.records['disclosure_analysis'][0]
            key = f"dart:{analysis['payload']['document_ref']['receipt_no']}"
            self.assertEqual(receive(key, analysis['payload']), 201)
            self.assertEqual(receive(key, analysis['payload']), 200)
            again = copy.deepcopy(analysis)
            again['revision'] = 2
            again['payload']['reasons'] = ['reanalysis']
            ce.RecordLedger().add(again)  # a new revision is valid for the central contract ...
            self.assertEqual(receive(key, again['payload']), 409)  # ... but would be 409 on the dashboard

    def test_adapter_makes_no_dashboard_records(self):
        self.assertEqual(self.MODE, 'simulated')
        self.assertEqual({r['record_type'] for r in self.flat}, set(ce.RECORD_TYPES))
        text = '\n'.join((self.dir / 'a' / f).read_text(encoding='utf-8') for f in os.listdir(self.dir / 'a'))
        for word in ('event_id', 'Idempotency-Key', 'importance_version', '/events', 'Authorization'):
            self.assertNotIn(word, text.replace('dashboard_event_id', ''))


class C3ImportTest(unittest.TestCase):
    def test_export_runs_with_v1_modules_and_network_blocked(self):
        result = subprocess.run([sys.executable, '-I', '-X', 'utf8', '-B', '-c', GUARD, ','.join(V1_ROOTS),
                                 str(WORKTREE)], capture_output=True, text=True, encoding='utf-8', timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(out['v1'], [])
        self.assertEqual(out['counts']['disclosure_analysis'], 54)

    def test_source_names_no_sending_code(self):
        source = Path(ce.__file__).read_text(encoding='utf-8')
        for name in V1_ROOTS + ('urllib.request', 'socket', 'telegram', 'transport('):
            self.assertNotIn(f'import {name}', source)
            self.assertNotIn(f'from {name}', source)


class C4IdempotencyTest(ExportCase):
    def test_second_export_is_byte_identical(self):
        ce.export(self.dir / 'b', self.inputs, now_utc=NOW)
        for name in sorted(os.listdir(self.dir / 'a')):
            self.assertEqual((self.dir / 'a' / name).read_bytes(), (self.dir / 'b' / name).read_bytes(), name)

    def test_same_key_same_content_noop_other_content_error(self):
        ledger = ce.RecordLedger()
        record = self.records['disclosure_document'][0]
        self.assertEqual(ledger.add(record), 'added')
        self.assertEqual(ledger.add(copy.deepcopy(record)), 'unchanged')
        changed = copy.deepcopy(record)
        changed['payload']['title'] = '다른 제목'
        with self.assertRaises(ce.ContractError) as e:
            ledger.add(changed)
        self.assertEqual(e.exception.code, 'conflict')

    def test_reanalysis_is_a_new_revision(self):
        ledger = ce.RecordLedger()
        first = self.records['disclosure_analysis'][0]
        ledger.add(first)
        second = copy.deepcopy(first)
        second['revision'] = 2
        second['payload']['analyzed_at_utc'] = '2026-12-07T00:00:00Z'
        self.assertEqual(ledger.add(second), 'added')
        clash = copy.deepcopy(second)
        clash['payload']['final_grade'], clash['payload']['v1_compat'] = 'critical', 'high'
        with self.assertRaises(ce.ContractError):
            ledger.add(clash)


class C5CorrectionTest(ExportCase):
    def test_all_eleven_relations_are_exported_confirmed(self):
        rel = self.records['disclosure_relation']
        self.assertEqual(len(rel), 11)
        self.assertTrue(all(r['payload']['status'] == 'confirmed' and r['revision'] == 1 for r in rel))
        docs = {r['producer_record_id'] for r in self.records['disclosure_document']}
        for r in rel:
            self.assertIn(r['payload']['corrects_document_id'], docs)
            self.assertIn(r['payload']['correction_document_id'], docs)

    def test_hold_is_not_exported(self):
        case = copy.deepcopy(self.inputs['relations'][0])
        case['expected'] = cl.build_relation(case['receipt'], {'status': 'unresolved', 'reason': 'family_missing',
                                                               'original': None, 'candidates': [], 'prior_revisions': []})
        with self.assertRaises(ce.ContractError):
            ce.relation_record(case)
        held = ce.envelope('disclosure_relation', f"{case['receipt']}:corrects", case['expected'])
        with self.assertRaises(ce.ContractError):
            ce.validate_record(held)

    def test_self_reference_and_cycle_are_refused(self):
        bad = copy.deepcopy(self.inputs)
        bad['relations'] = copy.deepcopy(bad['relations'])
        bad['relations'][0]['expected']['corrects_document_id'] = bad['relations'][0]['receipt']
        with self.assertRaises(cl.RelationError):
            ce.build_records(bad)

    def test_relation_order_does_not_change_the_export(self):
        reordered = dict(self.inputs, relations=list(reversed(self.inputs['relations'])))
        ce.export(self.dir / 'r', reordered, now_utc=NOW)
        for name in sorted(os.listdir(self.dir / 'a')):
            self.assertEqual((self.dir / 'a' / name).read_bytes(), (self.dir / 'r' / name).read_bytes(), name)


class C6ValuesTest(ExportCase):
    def test_probabilities_are_repr_float_strings(self):
        for (_, receipt), (item, _, _) in self.inputs['engine_items'].items():
            payload = self.analysis(receipt)['payload']
            decision = item.decision
            if decision['state'] == 'answered':
                self.assertEqual(payload['confidence'], repr(float(decision['confidence'])))
                self.assertEqual(payload['probabilities'],
                                 {g: repr(float(decision['probabilities'][g])) for g in ge.GRADES})

    def test_zero_and_unknown_differ(self):
        flags = [r['payload']['flags'] for r in self.records['disclosure_analysis']]
        self.assertIn({'unsupported_number': None, 'unknown_as_zero': None}, flags)   # DART-005 cases: not traced
        self.assertIn({'unsupported_number': 0, 'unknown_as_zero': 0}, flags)
        self.assertTrue(all(r['payload']['published_at_utc'] is None for r in self.records['disclosure_document']))
        self.assertTrue(all(r['payload']['corp_code'] is None for r in self.records['disclosure_document']))

    def test_numbers_are_strings_with_units(self):
        numbers = [n for r in self.records['disclosure_analysis'] for n in r['payload']['verified_numbers']]
        self.assertTrue(numbers and all(isinstance(n['value'], str) for n in numbers))
        self.assertIn('원', {n['unit'] for n in numbers})
        self.assertTrue({'supported'} <= {n['status'] for n in numbers})

    def test_times_are_utc(self):
        for r in self.flat:
            for path, value in ce._walk(r['payload']):
                if path.split('.')[-1].endswith('_utc') and value is not None:
                    self.assertRegex(value, r'Z$', path)
        self.assertRegex(self.manifest['generated_at_utc'], r'Z$')

    def test_floats_and_kst_times_are_rejected(self):
        record = copy.deepcopy(self.records['disclosure_analysis'][0])
        record['payload']['confidence'] = 0.5
        with self.assertRaises(ce.ContractError):
            ce.validate_record(record)
        record = copy.deepcopy(self.records['disclosure_analysis'][0])
        record['payload']['analyzed_at_utc'] = '2026-12-06T08:00:00+09:00'
        with self.assertRaises(ce.ContractError):
            ce.validate_record(record)


class C7ValidationTest(ExportCase):
    def test_unsupported_major_version(self):
        record = copy.deepcopy(self.records['disclosure_document'][0])
        record['contract_version'] = '2.0'
        with self.assertRaises(ce.ContractError) as e:
            ce.validate_record(record)
        self.assertEqual(e.exception.code, 'version')
        record['contract_version'] = '1.1'
        ce.validate_record(record)

    def test_missing_fields(self):
        for rtype in ce.RECORD_TYPES:
            record = copy.deepcopy(self.records[rtype][0])
            del record['payload'][ce.REQUIRED[rtype][0]]
            with self.assertRaises(ce.ContractError) as e:
                ce.validate_record(record)
            self.assertEqual(e.exception.code, 'missing')
        record = copy.deepcopy(self.records['disclosure_document'][0])
        del record['revision']
        with self.assertRaises(ce.ContractError):
            ce.validate_record(record)

    def test_bad_ids_and_revisions(self):
        record = copy.deepcopy(self.records['disclosure_analysis'][0])
        for field, value in (('producer_record_id', '20260101000001'), ('revision', 0), ('revision', '1'),
                             ('producer', 'someone-else'), ('record_type', 'event')):
            broken = dict(record, **{field: value})
            with self.assertRaises(ce.ContractError, msg=field):
                ce.validate_record(broken)


class ExclusionTest(ExportCase):
    def test_summary_off_by_default_and_switchable(self):
        payloads = [r['payload'] for r in self.records['disclosure_analysis']]
        self.assertTrue(all(p['summary_text'] is None and p['summary_transfer'] == ce.SUMMARY_PENDING for p in payloads))
        self.assertEqual(self.manifest['settings']['summary_transfer'], ce.SUMMARY_PENDING)
        on = ce.export(self.dir / 's', self.inputs, now_utc=NOW, include_summary=True)
        self.assertEqual(on['settings']['summary_transfer'], 'included')
        texts = [r['payload']['summary_text'] for r in ce.read_export(self.dir / 's')['disclosure_analysis']]
        self.assertTrue(all(isinstance(t, str) and t for t in texts))

    def test_no_disclosure_text_prompt_or_local_path(self):
        blob = '\n'.join((self.dir / 'a' / f).read_text(encoding='utf-8') for f in os.listdir(self.dir / 'a'))
        self.assertNotIn(str(self.dir), blob)
        self.assertNotIn(self.dir.as_posix(), blob)
        self.assertIsNone(ce.LOCAL_PATH.search(blob))
        for case in self.inputs['cases'].values():
            longest = max(case['case']['input'].splitlines(), key=len)
            if len(longest) > 30:
                self.assertNotIn(longest, blob)
            self.assertNotIn(case['summary'][:60], blob)
        record = copy.deepcopy(self.records['disclosure_document'][0])
        record['payload']['title'] = 'C:\\Users\\x\\file'
        with self.assertRaises(ce.ContractError):
            ce.validate_record(record)

    def test_export_requires_utc_now(self):
        with self.assertRaises(ValueError):
            ce.export(self.dir / 'x', self.inputs, now_utc='2026-12-06 09:00')


if __name__ == '__main__':
    unittest.main()
