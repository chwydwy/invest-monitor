"""DART-012B: v2 grades -> the v1 dashboard outbox (docs/DART-012-DESIGN.md 0절, docs/DART-012B-TASK.md).

One `INSERT OR IGNORE` row per disclosure into the existing `outbox` table; the existing `dashboard-sender`
sends it to `/events`. No Telegram, no import of v1 code: the outbox is written through its table contract only.

Safety in code (there is no mock or shadow stage):
- delivery is off unless switched on (`parallel delivery --on`); `DART_V2_DELIVERY=off` forces it off;
- the outbox is opened read-write without create; its columns must equal the v1 table or nothing is written;
- the v1 size limits are checked before insert (nothing is cut);
- a receipt is offered once, with its first final grade; failures are not sent but retried once.
"""
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

OUTBOX_ENV = 'DART_V2_OUTBOX'
MODE_ENV = 'DART_V2_DELIVERY'
MAX_BYTES = 65536          # v1 dashboard_outbox.MAX_BYTES (whole request, UTF-8)
MAX_AI_CHARS = 40000       # v1 dashboard_outbox.MAX_AI_CHARS (JavaScript UTF-16 units of `analysis`)
IMPORTANCE_VERSION = 1     # Work decision (design 0절 Q4)
RETRY_DELAY = 1800         # a failed item is retried once, in a slot at least 30 minutes later
RANK = {'exclude': 0, 'normal': 1, 'critical': 2}
IMPORTANCE = {'critical': 'high', 'normal': 'normal'}
# failures that may pass on a later attempt; others (body_too_large, input_over_tpm, budget_exhausted) do not
RETRY_DETAILS = ('provider_error', 'body_unavailable', 'decision_invalid', 'summary_held')
FINAL = ('inserted', 'duplicate', 'hold_size', 'skipped_exclude', 'failed')
# (name, type, notnull, default, pk) of the v1 outbox table (dashboard_outbox._connect)
OUTBOX_COLUMNS = (('event_id', 'TEXT', 0, None, 1), ('payload', 'TEXT', 1, None, 0),
                  ('state', 'TEXT', 1, "'pending'", 0), ('attempts', 'INTEGER', 1, '0', 0),
                  ('created_at', 'TEXT', 1, None, 0), ('delivered_at', 'TEXT', 0, None, 0),
                  ('last_status', 'INTEGER', 0, None, 0), ('next_attempt_at', 'TEXT', 0, None, 0),
                  ('last_error', 'TEXT', 0, None, 0))
SCHEMA = '''CREATE TABLE IF NOT EXISTS deliveries (
    receipt TEXT PRIMARY KEY, state TEXT NOT NULL, importance TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    at REAL NOT NULL, reason TEXT);'''


# --- switch ---

def setting(store):
    return store.get('delivery') or {'mode': 'off'}


def active(store, environ=None):
    """(on, since): on only when switched on and not forced off by the environment."""
    environ = os.environ if environ is None else environ
    value = setting(store)
    if environ.get(MODE_ENV, '').strip().lower() == 'off' or value.get('mode') != 'live':
        return False, None
    return True, value['since']


def switch(store, on, now):
    """On: deliver grades made from now on. Off: grades only (the parallel behaviour)."""
    store.put('delivery', {'mode': 'live', 'since': now} if on else {'mode': 'off', 'at': now})
    return setting(store)


# --- mapping ---

def importance_for(grade):
    """('send', 'high'|'normal') | ('exclude', None) | ('failed', reason) for one `grades` row."""
    if grade['detail']:
        return 'failed', grade['detail']
    final = grade['final_grade']
    if final in IMPORTANCE:
        return 'send', IMPORTANCE[final]
    if final == 'exclude':
        return 'exclude', None
    reasons = json.loads(grade['reasons'] or '[]')
    if 'critical_guard' in reasons:
        return 'send', 'high'
    probabilities = json.loads(grade['probabilities']) if grade['probabilities'] else None
    if probabilities:
        # review: the higher of the two most probable grades (user decision: when in doubt, the higher one)
        top = sorted(RANK, key=lambda g: probabilities.get(g, 0), reverse=True)[:2]
        chosen = max(top, key=RANK.get)
    else:
        chosen = grade['model_grade']
    if chosen in IMPORTANCE:
        return 'send', IMPORTANCE[chosen]
    if chosen == 'exclude':
        return 'exclude', None
    return 'failed', 'no_grade'


def clean_title(title):
    return re.sub(r'^\([^)]+\)\s*', '', title or '').strip()


def payload_for(item, analysis, importance):
    """The v1 `/events` payload (same fields and order as pipeline_runtime + importance_version 1)."""
    title = clean_title(item['title'])
    receipt = item['receipt']
    return {'source': 'dart', 'source_id': receipt, 'receipt_no': receipt, 'company': item['company'],
            'title': title, 'url': item['link'] or f'https://dart.fss.or.kr/api/link.jsp?rcpNo={receipt}',
            'published_at': None, 'published_at_original': item['pub_original'],
            'monitor_groups': json.loads(item['groups'] or '[]'), 'sector': None,
            'disclosure_type': title.split(' - ', 1)[-1] if ' - ' in title else None,
            'analysis': analysis, 'importance': importance, 'importance_version': IMPORTANCE_VERSION}


def encode(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':'))


def size_error(payload, encoded):
    value = payload.get('analysis')
    if not isinstance(value, str) or not value.strip():
        return 'missing_ai_text'
    if len(value.encode('utf-16-le')) // 2 > MAX_AI_CHARS:
        return 'ai_text_too_long'
    if len(encoded.encode('utf-8')) > MAX_BYTES:
        return 'payload_too_large'
    return None


# --- outbox ---

def schema_error(db):
    columns = tuple((r[1], r[2].upper(), r[3], r[4], r[5]) for r in db.execute('PRAGMA table_info(outbox)'))
    if not columns:
        return 'outbox_table_missing'
    if columns != OUTBOX_COLUMNS:
        return 'outbox_columns_differ'
    return None


def open_outbox(path):
    """Existing file only (never created), short busy wait, the caller's transactions only."""
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise FileNotFoundError('outbox file missing')
    db = sqlite3.connect(f'file:{path.as_posix()}?mode=rw', uri=True, timeout=10, isolation_level=None)
    db.execute('PRAGMA busy_timeout=10000')
    return db


def insert(path, rows, now):
    """rows: [(event_id, encoded payload)] -> ({event_id: 'inserted'|'duplicate'}, None) or ({}, attention)."""
    created = datetime.fromtimestamp(now, timezone.utc).isoformat()
    try:
        with closing(open_outbox(path)) as db:
            problem = schema_error(db)
            if problem:
                return {}, problem
            out = {}
            db.execute('BEGIN IMMEDIATE')
            try:
                for event_id, encoded in rows:
                    added = db.execute('INSERT OR IGNORE INTO outbox (event_id, payload, state, created_at, last_error) '
                                       "VALUES (?, ?, 'pending', ?, NULL)", (event_id, encoded, created)).rowcount
                    out[event_id] = 'inserted' if added else 'duplicate'
                db.execute('COMMIT')
            except BaseException:
                db.execute('ROLLBACK')
                raise
            return out, None
    except FileNotFoundError:
        return {}, 'outbox_missing'
    except sqlite3.Error as exc:
        return {}, f'outbox_error:{type(exc).__name__}:{str(exc)[:60]}'


# --- steps (called by parallel.run_once in live mode) ---

def _record(db, receipt, state, importance, now, reason):
    db.execute('''INSERT INTO deliveries (receipt, state, importance, attempts, at, reason) VALUES (?,?,?,1,?,?)
        ON CONFLICT(receipt) DO UPDATE SET state=excluded.state, importance=excluded.importance,
        attempts=deliveries.attempts+1, at=excluded.at, reason=excluded.reason''',
               (receipt, state, importance, now, reason))


def schedule_retries(store, since, now):
    """A retryable failure graded at least RETRY_DELAY ago is sent back once to the step that failed.

    Its grade row is deleted, so a grade seen later next to a 'retry' delivery row is the new one."""
    rows = store.rows(f'''SELECT g.receipt, g.detail, s.state AS summary_state FROM grades g
        LEFT JOIN summaries s ON s.receipt=g.receipt
        LEFT JOIN deliveries d ON d.receipt=g.receipt
        WHERE g.graded_at>=? AND g.graded_at<=? AND d.receipt IS NULL
          AND g.detail IN ({",".join("?" * len(RETRY_DETAILS))})''', (since, now - RETRY_DELAY, *RETRY_DETAILS))
    for row in rows:
        if row['detail'] == 'body_unavailable':
            state, column = 'body', 'body_attempts'
        elif row['detail'] == 'decision_invalid' or (row['detail'] == 'provider_error' and
                                                     row['summary_state'] == 'summarized'):
            state, column = 'decision', 'decision_attempts'
        else:
            state, column = 'summary', 'flash_attempts'
        with store.db() as db:
            db.execute('DELETE FROM grades WHERE receipt=?', (row['receipt'],))
            db.execute(f"UPDATE items SET state=?, reason='retry', {column}=0, updated=? WHERE receipt=?",
                       (state, now, row['receipt']))
            _record(db, row['receipt'], 'retry', None, now, row['detail'])
    return len(rows)


def deliver(store, outbox, since, now):
    """Offer every grade made since the switch that has no final delivery state. Returns counts."""
    rows = store.rows(f'''SELECT g.*, i.title, i.company, i.link, i.pub_original, i.groups, s.output AS analysis,
            d.state AS d_state FROM grades g JOIN items i ON i.receipt=g.receipt
        LEFT JOIN summaries s ON s.receipt=g.receipt AND s.state='summarized'
        LEFT JOIN deliveries d ON d.receipt=g.receipt
        WHERE g.graded_at>=? AND (d.state IS NULL OR d.state NOT IN ({",".join("?" * len(FINAL))}))
        ORDER BY g.graded_at, g.receipt''', (since, *FINAL))
    counts, pending = {}, []
    with store.db() as db:
        for row in rows:
            verdict, value = importance_for(row)
            if verdict == 'failed':
                if row['d_state'] is None and value in RETRY_DETAILS:
                    continue                               # schedule_retries sends it back after RETRY_DELAY
                _record(db, row['receipt'], 'failed', None, now, value)
                counts['failed'] = counts.get('failed', 0) + 1
                continue
            if verdict == 'exclude':
                _record(db, row['receipt'], 'skipped_exclude', None, now, None)
                counts['skipped_exclude'] = counts.get('skipped_exclude', 0) + 1
                continue
            payload = payload_for(row, row['analysis'], value)
            encoded = encode(payload)
            problem = size_error(payload, encoded)
            if problem:
                _record(db, row['receipt'], 'hold_size', value, now, problem)
                counts['hold_size'] = counts.get('hold_size', 0) + 1
                continue
            pending.append((row['receipt'], value, encoded))
    attention = None
    if pending:
        if not outbox:
            attention = 'outbox_not_configured'
        else:
            result, attention = insert(outbox, [(f'dart:{r}', e) for r, _, e in pending], now)
        with store.db() as db:
            for receipt, value, _ in pending:
                if attention:
                    state = 'hold_schema' if attention.startswith('outbox_table') or \
                        attention.startswith('outbox_columns') else 'pending'
                    _record(db, receipt, state, value, now, attention)
                else:
                    state = result[f'dart:{receipt}']
                    _record(db, receipt, state, value, now, None)
                counts[state] = counts.get(state, 0) + 1
    store.put('delivery_attention', {'reason': attention, 'at': now} if attention else None)
    return dict(counts, attention=attention) if attention else counts


def summary(store, environ=None):
    environ = os.environ if environ is None else environ
    on, since = active(store, environ)
    rows = store.rows('SELECT state, COUNT(*) AS n FROM deliveries GROUP BY state')
    failed = store.rows("SELECT receipt, reason FROM deliveries WHERE state IN ('failed','hold_size','hold_schema') "
                        'ORDER BY at DESC LIMIT 20')
    attention = store.get('delivery_attention')
    return {'mode': 'live' if on else 'off', 'setting': setting(store).get('mode'),
            'forced_off': environ.get(MODE_ENV, '').strip().lower() == 'off', 'since': since,
            'outbox_configured': bool(environ.get(OUTBOX_ENV)), 'states': {r['state']: r['n'] for r in rows},
            'held_or_failed': failed, 'ATTENTION': attention['reason'] if attention else None}
