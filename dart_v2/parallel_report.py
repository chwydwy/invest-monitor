"""DART-011B: comparison report against a v1 database copy, and local public-contract export.

The v1 copy is opened read only (`mode=ro`, `query_only`), its hash is checked before and after, and only the
dart rows of `discoveries` and `jobs` are read. Telegram texts (`outputs`), news rows and settings are never read.
The report holds titles, short summary excerpts, grades and links only (DESIGN 3; DART-011A-REVIEW 2).
"""
import csv
import hashlib
import io
import json
import random
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from . import correction_link as cl
from . import grade_engine as ge
from . import parallel as pl
from . import viewer_text as vt

GRADES = ('exclude', 'normal', 'critical')
LABELS = {'exclude': '제외', 'normal': '일반', 'critical': '중요', 'review': '검토', 'pre_excluded': '사전 제외',
          'v1_unavailable': 'v1 처리 불가', 'v1_absent': 'v1 없음', 'not_target': '대상 아님', 'earnings': '잠정실적',
          'pending': '처리 중', 'v2_absent': 'v2 없음'}
WORDS = {'중요': 'critical', '일반': 'normal', '제외': 'exclude', 'critical': 'critical', 'normal': 'normal',
         'exclude': 'exclude'}
MAX_JUDGING = 20
EXCERPT = 200
CRITICAL_CANDIDATES_NEEDED = 20       # DART-011A-REVIEW 2: "critical missed 0" only counts with >= 20 candidates
MAX_REVIEW_RATE = 0.25


def risk(a, b):
    pair = {a, b}
    if pair == {'critical', 'exclude'}:
        return 1
    if pair == {'critical', 'normal'}:
        return 2
    if pair == {'normal', 'exclude'}:
        return 3
    return None


# --- v1 copy ---

def open_copy(path):
    path = Path(path)
    if path.name.casefold() in pl.RESERVED_DB_NAMES:
        raise ValueError('use a copy made with sqlite3 .backup, not the live v1 database file')
    if not path.is_file():
        raise FileNotFoundError('v1 copy missing')
    uri = path.resolve().as_uri() + '?mode=ro'
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only = ON')
    return db


def v1_grade(discovery, job):
    """DESIGN 3.1: v1 outcome of one receipt as a comparison label."""
    if job is not None:
        if job['state'] == 'excluded':
            return 'pre_excluded', job['reason']
        if job['state'] != 'complete':
            return 'v1_unavailable', job['state']
        result = json.loads(job['result'] or '{}')
        if result.get('decision') == 'NO_SEND':
            return 'exclude', None
        if result.get('decision') == 'SEND':
            return ('critical', None) if result.get('importance') == 'high' else ('normal', result.get('importance')
                                                                                   or 'score_mode')
        return 'v1_unavailable', 'unknown_result'
    if discovery is None:
        return 'v1_absent', None
    if discovery['state'] == 'excluded':
        return 'pre_excluded', discovery['reason']
    return 'v1_unavailable', discovery['reason'] or discovery['state']


def v1_summary(job):
    if job is None or job['state'] != 'complete':
        return None
    result = json.loads(job['result'] or '{}')
    text = result.get('content') or ''
    lines = [x for x in text.splitlines() if not re.match(r'\s*(IMPORTANCE|SCORE)\s*:', x, re.I) and x.strip() != 'NO_SEND']
    text = ' '.join(x.strip() for x in lines if x.strip())
    return text[:EXCERPT] or None


def read_v1(path, days):
    """receipt -> (label, detail, summary excerpt) for v1 dart receipts whose receipt date is in `days`."""
    with closing(open_copy(path)) as db:
        discoveries = {r['id'].split(':', 1)[-1]: dict(r) for r in db.execute(
            "SELECT id, state, reason FROM discoveries WHERE id LIKE 'dart:%'")}
        jobs = {r['id'].split(':', 1)[-1]: dict(r) for r in db.execute(
            "SELECT id, state, result, reason FROM jobs WHERE source='dart'")}
    out = {}
    for receipt in set(discoveries) | set(jobs):
        if not re.fullmatch(r'\d{14}', receipt) or f'{receipt[:4]}-{receipt[4:6]}-{receipt[6:8]}' not in days:
            continue
        label, detail = v1_grade(discoveries.get(receipt), jobs.get(receipt))
        out[receipt] = (label, detail, v1_summary(jobs.get(receipt)))
    return out


# --- v2 side ---

def read_v2(store):
    items = {r['receipt']: r for r in store.rows('SELECT * FROM items')}
    grades = {r['receipt']: r for r in store.rows('SELECT * FROM grades')}
    summaries = {r['receipt']: r for r in store.rows(
        'SELECT receipt, state, output, input_chars, sent_chars, cut, input_complete FROM summaries')}
    relations = {r['receipt']: r for r in store.rows('SELECT receipt, status, diff_available FROM relations')}
    out = {}
    for receipt, item in items.items():
        grade = grades.get(receipt)
        if item['state'] == 'graded' and grade:
            label = grade['final_grade']
        else:
            label = {'excluded': 'pre_excluded', 'earnings': 'earnings', 'not_target': 'not_target'}.get(item['state'],
                                                                                                     'pending')
        summary = summaries.get(receipt)
        out[receipt] = {'label': label, 'item': item, 'grade': grade, 'relation': relations.get(receipt),
                        'summary': (summary['output'] or '')[:EXCERPT] if summary and summary['output'] else None,
                        'input_chars': summary and summary['input_chars'],
                        'truncated': bool(summary and summary['cut']),
                        'sent_chars': summary and summary['sent_chars'],
                        # DART-011H: the rest of the document was not read, so its whole length is unknown
                        'read_partially': bool(summary and summary['input_complete'] == 0)}
    return out


def compare(v1, v2, store, seed):
    receipts = sorted(set(v1) | {r for r, v in v2.items() if v['label'] != 'not_target'})
    rows = []
    for receipt in receipts:
        left = v1.get(receipt, ('v1_absent', None, None))
        right = v2.get(receipt)
        label = right['label'] if right else 'v2_absent'
        grade = right and right['grade']
        item = right and right['item']
        rows.append({'receipt': receipt, 'link': vt.main_url(receipt),
                     'company': item and item['company'], 'title': item and item['title'],
                     'v1': left[0], 'v1_detail': left[1], 'v2': label,
                     'v2_with_rule': grade['final_with_rule'] if grade else label,
                     'v2_model': grade and grade['model_grade'], 'v2_confidence': grade and grade['confidence'],
                     'v2_detail': grade and grade['detail'], 'v2_reasons': json.loads(grade['reasons']) if grade else [],
                     'correction': bool(item and item['is_correction']),
                     'diff_available': None if not (right and right['relation']) else bool(right['relation']['diff_available']),
                     'risk': risk(left[0], label) if left[0] in GRADES and label in GRADES else None,
                     'v1_summary': left[2], 'v2_summary': right and right['summary'],
                     'input_truncated': bool(right and right['truncated']), 'input_chars': right and right['input_chars'],
                     'sent_chars': right and right['sent_chars'], 'read_partially': bool(right and right['read_partially'])})
    graded_both = [r for r in rows if r['v1'] in GRADES and r['v2'] in GRADES]
    # DART-011C: bodies summarized from their front part are counted in their own column, not in the agreement.
    both = [r for r in graded_both if not r['input_truncated']]
    truncated_both = [r for r in graded_both if r['input_truncated']]
    confusion = {a: {b: 0 for b in GRADES} for a in GRADES}
    for r in both:
        confusion[r['v1']][r['v2']] += 1
    graded = [r for r in rows if r['v2'] in GRADES + ('review',)]
    review = [r for r in graded if r['v2'] == 'review']
    review_rule = [r for r in graded if r['v2_with_rule'] == 'review']
    rule_cases = [r for r in rows if r['correction'] and r['v2_model'] == 'critical']
    candidates = [r for r in rows if r['v1'] == 'critical' or r['v2_model'] == 'critical']
    disagreements = sorted([r for r in graded_both if r['risk']], key=lambda r: (r['risk'], r['receipt']))
    truncated = [r for r in rows if r['input_truncated']]
    usage = store.rows('SELECT pacific_day, model, COUNT(*) AS n FROM calls GROUP BY pacific_day, model ORDER BY 1, 2')
    stats = {
        'compared': len(rows), 'both_graded': len(both),
        'agreement': sum(r['v1'] == r['v2'] for r in both), 'agreement_rate': (
            round(sum(r['v1'] == r['v2'] for r in both) / len(both), 4) if both else None),
        'confusion_v1_rows_v2_columns': confusion,
        'v1_labels': dict(Counter(r['v1'] for r in rows)), 'v2_labels': dict(Counter(r['v2'] for r in rows)),
        'v2_review': len(review), 'v2_review_rate': round(len(review) / len(graded), 4) if graded else None,
        'v2_review_by_reason': dict(Counter(r['v2_detail'] or '+'.join(r['v2_reasons']) or 'none' for r in review)),
        'ai_unavailable': sum('ai_unavailable' in r['v2_reasons'] for r in graded),
        'ai_unavailable_rate': round(sum('ai_unavailable' in r['v2_reasons'] for r in graded) / len(graded), 4)
        if graded else None,
        'long_input': sum(r['v2_detail'] == 'input_over_tpm' for r in graded),
        'body_too_large': sum(r['v2_detail'] == 'body_too_large' for r in graded),
        'input_truncated': {
            'count': len(truncated), 'rate': round(len(truncated) / len(graded), 4) if graded else None,
            'input_chars': length_summary([r['input_chars'] for r in truncated if not r['read_partially']]),
            'read_partially': sum(r['read_partially'] for r in truncated),   # whole length unknown (DART-011H)
            'sent_chars': length_summary([r['sent_chars'] for r in truncated]),
            'both_graded': len(truncated_both), 'agreement': sum(r['v1'] == r['v2'] for r in truncated_both),
            'agreement_rate': (round(sum(r['v1'] == r['v2'] for r in truncated_both) / len(truncated_both), 4)
                               if truncated_both else None)},
        'corrections': sum(r['correction'] for r in rows if r['v2'] not in ('v2_absent', 'not_target')),
        'diff_unavailable': sum(r['diff_available'] is False for r in rows),
        'disagreements_by_risk': dict(Counter(r['risk'] for r in disagreements)),
        'pre_exclusion_mismatch': sum((r['v1'] == 'pre_excluded') != (r['v2'] == 'pre_excluded') for r in rows
                                      if r['v1'] not in ('v1_absent',) and r['v2'] not in ('v2_absent',)),
        'v1_absent': sum(r['v1'] == 'v1_absent' for r in rows), 'v2_absent': sum(r['v2'] == 'v2_absent' for r in rows),
        'critical_candidates': len(candidates),
        'critical_candidates_enough': len(candidates) >= CRITICAL_CANDIDATES_NEEDED,
        'correction_rule': {'cases': len(rule_cases), 'review_without_rule': len(review),
                            'review_with_rule': len(review_rule),
                            'review_rate_with_rule': round(len(review_rule) / len(graded), 4) if graded else None,
                            'review_rate_limit': MAX_REVIEW_RATE},
        'calls': usage, 'daily_cap': pl.DAILY_CAP,
        'gaps': store.rows('SELECT day, reason, recovered_at, recovered_count FROM gaps ORDER BY id'),
        'recoveries': store.rows('SELECT day, total, pages, requests, added, state FROM recoveries ORDER BY day'),
    }
    judging = select_judging(disagreements, rule_cases, seed)
    return rows, stats, disagreements, judging


def length_summary(values):
    """Count, min, median, max and buckets of original body lengths (characters)."""
    values = sorted(v for v in values if v is not None)
    if not values:
        return {'count': 0}
    buckets = Counter('under 80k' if v < 80_000 else '80k-160k' if v < 160_000 else '160k+' for v in values)
    return {'count': len(values), 'min': values[0], 'median': values[len(values) // 2], 'max': values[-1],
            'buckets': dict(buckets)}


def select_judging(disagreements, rule_cases, seed, limit=MAX_JUDGING):
    """Risk 1 and 2 all, then corrections graded critical by the model, then risk 3 by a fixed seed."""
    chosen = [r for r in disagreements if r['risk'] in (1, 2)]
    seen = {r['receipt'] for r in chosen}
    for r in rule_cases:
        if len(chosen) >= limit:
            break
        if r['receipt'] not in seen:
            chosen.append(r)
            seen.add(r['receipt'])
    rest = sorted((r for r in disagreements if r['risk'] == 3 and r['receipt'] not in seen), key=lambda r: r['receipt'])
    room = max(0, limit - len(chosen))
    chosen += random.Random(seed).sample(rest, min(room, len(rest)))
    return [dict(r, no=i) for i, r in enumerate(chosen, 1)]


def judging_csv(judging):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator='\n')
    writer.writerow(['번호', '접수번호', '링크', '회사', '제목', 'v1', 'v2', '위험도', '판정(중요/일반/제외)'])
    for r in judging:
        writer.writerow([r['no'], r['receipt'], r['link'], r['company'] or '', r['title'] or '', LABELS[r['v1']],
                         LABELS[r['v2']], r['risk'] or '정정+중요', ''])
    return buffer.getvalue()


def load_judgments(text):
    """{receipt: grade} from a filled judging CSV; one grade per row, blank rows are skipped."""
    out = {}
    for row in csv.DictReader(io.StringIO(text.lstrip('﻿'))):
        word = (row.get('판정(중요/일반/제외)') or '').strip()
        if not word:
            continue
        if word not in WORDS or not re.fullmatch(r'\d{14}', row.get('접수번호', '')):
            raise ValueError(f"row {row.get('번호')}: grade must be 중요, 일반 or 제외")
        out[row['접수번호']] = WORDS[word]
    return out


def markdown(stats, judging, meta):
    lines = ['# DART-011 병행 비교 보고서', '',
             f"- 생성: {meta['generated_kst']}, v2 기간(KST): {meta['days'][0] if meta['days'] else '-'} ~ "
             f"{meta['days'][-1] if meta['days'] else '-'}",
             f"- v1 사본 SHA-256: `{meta['v1_copy_sha256']}` (읽기 전후 동일: {meta['v1_copy_unchanged']})",
             f"- 정책: `{meta['policy_sha256'][:16]}…` ({meta['policy_version']})", '',
             '## 요약', '',
             f"- 비교 {stats['compared']}건, 양쪽 등급 있음 {stats['both_graded']}건, 일치 {stats['agreement']}건"
             f" (일치율 {stats['agreement_rate']})",
             f"- v2 review {stats['v2_review']}건 (비율 {stats['v2_review_rate']}), ai_unavailable "
             f"{stats['ai_unavailable']}건, 긴 본문 {stats['long_input']}건, 본문 과대(body_too_large) "
             f"{stats['body_too_large']}건",
             f"- 정정 {stats['corrections']}건, 차이 표 읽기 불가 {stats['diff_unavailable']}건",
             f"- 앞부분 입력(긴 본문) {stats['input_truncated']['count']}건 (비율 {stats['input_truncated']['rate']}),"
             f" 원래 길이 {stats['input_truncated']['input_chars']} (앞부분만 읽어 전체 길이 모름 "
             f"{stats['input_truncated']['read_partially']}건), 보낸 길이 {stats['input_truncated']['sent_chars']},"
             f" 이 건들의 일치 "
             f"{stats['input_truncated']['agreement']}/{stats['input_truncated']['both_graded']}"
             f" (일치율 {stats['input_truncated']['agreement_rate']}, 위 일치율에는 넣지 않음)",
             f"- critical 후보 {stats['critical_candidates']}건 (20건 이상: {stats['critical_candidates_enough']})",
             f"- 정정+critical→review 규칙 적용 시 review {stats['correction_rule']['review_with_rule']}건"
             f" (비율 {stats['correction_rule']['review_rate_with_rule']}, 대상 {stats['correction_rule']['cases']}건)",
             f"- 불일치(위험도별): {stats['disagreements_by_risk']}", '',
             '## 혼동표 (행 v1, 열 v2)', '', '| v1 \\ v2 | 제외 | 일반 | 중요 |', '|---|---|---|---|']
    for a in GRADES:
        c = stats['confusion_v1_rows_v2_columns'][a]
        lines.append(f"| {LABELS[a]} | {c['exclude']} | {c['normal']} | {c['critical']} |")
    lines += ['', '## 판정 대상', '', '| 번호 | 회사 | 제목 | v1 | v2 | 위험도 | 링크 |', '|---|---|---|---|---|---|---|']
    for r in judging:
        lines.append(f"| {r['no']} | {r['company'] or ''} | {(r['title'] or '').replace('|', '/')} | {LABELS[r['v1']]} | "
                     f"{LABELS[r['v2']]} | {r['risk'] or '정정+중요'} | {r['link']} |")
    lines += ['', '판정은 `judging.csv`의 마지막 칸에 중요·일반·제외 중 하나만 적는다.', '']
    return '\n'.join(lines)


def build_report(store, v1_copy, out_dir, *, seed, now=None):
    import time
    now = time.time() if now is None else now
    before = hashlib.sha256(Path(v1_copy).read_bytes()).hexdigest()
    days = sorted({pl.kst_day(r['collected_at']) for r in store.rows('SELECT collected_at FROM items')})
    v1 = read_v1(v1_copy, set(days))
    after = hashlib.sha256(Path(v1_copy).read_bytes()).hexdigest()
    if before != after:
        raise RuntimeError('the v1 copy changed while it was read')
    v2 = read_v2(store)
    rows, stats, disagreements, judging = compare(v1, v2, store, seed)
    pinned = pl.pins()['record']
    meta = {'generated_kst': pl.kst_text(now), 'days': days, 'v1_copy_sha256': before, 'v1_copy_unchanged': True,
            'seed': seed, 'policy_sha256': pinned['policy_sha256'], 'policy_version': pinned['policy_version'],
            'excluded': 'keys, settings, Telegram texts and news rows are not read or written'}
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    files = {
        'report.json': json.dumps({'meta': meta, 'stats': stats, 'disagreements': disagreements, 'judging': judging,
                                   'rows': rows}, ensure_ascii=False, indent=1, default=str) + '\n',
        'report.md': markdown(stats, judging, meta),
        'judging.csv': '﻿' + judging_csv(judging),
    }
    sums = {}
    for name, text in files.items():
        data = text.encode('utf-8')
        (out_dir / name).write_bytes(data)
        sums[name] = hashlib.sha256(data).hexdigest()
    (out_dir / 'SHA256SUMS.txt').write_bytes(''.join(f'{h}  {n}\n' for n, h in sums.items()).encode('ascii'))
    return {'files': sums, 'stats': stats, 'judging': judging, 'meta': meta}


# --- public contract export (local files only) ---

def export_contract(store, out_dir, now):
    """disclosure_document / disclosure_relation (confirmed) / disclosure_analysis records as local JSONL.

    Nothing is sent, and no `dart:<receipt>` dashboard key is produced: v1 owns that ID while v1 sends.
    """
    from . import central_export as ce   # imported here: its trial modules need a time zone database at import
    pinned = pl.pins()
    ledger = ce.RecordLedger()
    skipped = Counter()
    for item in store.rows("SELECT * FROM items WHERE state='graded' ORDER BY collected_at, receipt"):
        body = store.rows('SELECT * FROM bodies WHERE receipt=?', (item['receipt'],))
        if not body:
            skipped['no_body'] += 1
            continue
        body = body[0]
        case = pl.case_of(store, item)
        sources = [dict(s, read_at_kst=pl.kst_text(body['read_at'])) for s in json.loads(body['sources'] or '[]')]
        ledger.add(ce.document_record(dict(case, viewer=vt.main_url(item['receipt']), sources=sources)))
        relation = store.rows('SELECT * FROM relations WHERE receipt=?', (item['receipt'],))
        if relation and relation[0]['status'] == 'confirmed':
            ledger.add(relation_record(relation[0]))
        summary = store.rows('SELECT * FROM summaries WHERE receipt=?', (item['receipt'],))
        decision = store.rows('SELECT * FROM decisions WHERE receipt=?', (item['receipt'],))
        if not summary or summary[0]['state'] != 'summarized' or not decision:
            skipped['analysis_without_ai_answer'] += 1
            continue
        engine = pl.engine_input(store, item['receipt'])
        result = ge.evaluate(engine, pinned['policy'])
        flags = json.loads(summary[0]['flags'] or '{}')
        ledger.add(ce.analysis_record(engine, result, {'case': case, 'summary': summary[0]['output'], 'flags': flags},
                                      pinned['policy']))
    records = ledger.sorted_records()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data = ce._jsonl(records)
    (out_dir / 'records.jsonl').write_bytes(data)
    manifest = {'contract_version': ce.CONTRACT_VERSION, 'producer': ce.PRODUCER, 'generated_utc': pl.utc_text(now),
                'counts': dict(Counter(r['record_type'] for r in records)), 'skipped': dict(skipped),
                'files': {'records.jsonl': hashlib.sha256(data).hexdigest()},
                'policy_sha256': pinned['record']['policy_sha256'], 'transport': 'none (local files only)'}
    (out_dir / 'manifest.json').write_bytes((json.dumps(manifest, ensure_ascii=False, indent=1) + '\n').encode('utf-8'))
    return manifest


def relation_record(row):
    family, original = json.loads(row['family']), json.loads(row['original_family'] or 'null')
    evidence = []
    for page in (family, original):
        if page and page.get('evidence'):
            ev = page['evidence']
            evidence.append({'source': 'dart_viewer_family', 'url': ev['url'], 'read_at_utc': pl.utc_text(ev['read_at']),
                             'html_sha256': ev['html_sha256'], 'element': cl.ELEMENT, 'line': page.get('line')})
    judgement = {'status': row['status'], 'reason': row['reason'], 'original': row['original'], 'candidates': [],
                 'prior_revisions': sorted(v['receipt'] for v in family.get('versions', [])
                                           if v['is_correction'] and row['original'] < v['receipt'] < row['receipt'])}
    rec = cl.record(cl.build_relation(row['receipt'], judgement, evidence=evidence))
    from . import central_export as ce
    return ce.envelope(rec['record_type'], rec['producer_record_id'], rec['payload'], rec['revision'])
