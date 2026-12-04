"""Persistent request reservations for the isolated Gemini trial."""

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .replay import APPLICATION_ID, checked_db


@dataclass(frozen=True)
class Limits:
    rpm: int
    tpm: int
    rpd: int

    def __post_init__(self):
        if any(type(value) is not int or value <= 0 for value in (self.rpm, self.tpm, self.rpd)):
            raise ValueError('RPM, input TPM and RPD must be explicit positive integers')


@dataclass(frozen=True)
class Result:
    state: str
    reason: str
    retry_at: float | None = None
    value: object = None
    usage: dict | None = None
    finish_reason: str | None = None


def pacific_day(now):
    zone = ZoneInfo('America/Los_Angeles')
    date = datetime.fromtimestamp(now, zone).date()
    midnight = datetime.combine(date + timedelta(days=1), time.min, tzinfo=zone)
    return date.isoformat(), midnight.timestamp()


def minute_wait(rows, estimate, limits, now):
    count = len(rows)
    tokens = sum(row[1] for row in rows)
    wait = now
    for started, used in rows:
        if count < limits.rpm and tokens + estimate <= limits.tpm:
            break
        wait = started + 60
        count -= 1
        tokens -= used
    return wait


class Ledger:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def write(self):
        path, _ = checked_db(self.path)
        path.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            db.execute(f'PRAGMA application_id = {APPLICATION_ID}')
            yield db

    def reserve(self, project, mode, operation, call, now, limits, shared, max_attempts, live_cap):
        day, midnight = pacific_day(now)
        digest = hashlib.sha256(call.body).hexdigest()
        estimate = call.estimated_input
        with self.write() as db:
            db.execute('''
                CREATE TABLE IF NOT EXISTS gemini_attempts (
                    id INTEGER PRIMARY KEY, project TEXT NOT NULL, mode TEXT NOT NULL,
                    model TEXT NOT NULL, operation TEXT NOT NULL, digest TEXT NOT NULL,
                    started REAL NOT NULL, pacific_day TEXT NOT NULL, estimated_input INTEGER NOT NULL,
                    actual_input INTEGER, actual_output INTEGER, actual_thinking INTEGER, actual_total INTEGER,
                    state TEXT NOT NULL, reason TEXT NOT NULL, retry_at REAL, http_status INTEGER,
                    finish_reason TEXT
                )
            ''')
            if 'finish_reason' not in {row[1] for row in db.execute('PRAGMA table_info(gemini_attempts)')}:
                db.execute('ALTER TABLE gemini_attempts ADD COLUMN finish_reason TEXT')
            db.execute('''CREATE INDEX IF NOT EXISTS gemini_budget_window
                ON gemini_attempts(project, mode, started)''')
            db.execute('''CREATE INDEX IF NOT EXISTS gemini_budget_day
                ON gemini_attempts(project, mode, pacific_day)''')
            db.execute('''CREATE INDEX IF NOT EXISTS gemini_operation
                ON gemini_attempts(project, mode, operation, id)''')
            db.execute('''
                CREATE TABLE IF NOT EXISTS gemini_cooldown (
                    project TEXT, mode TEXT, model TEXT, until REAL NOT NULL, reason TEXT NOT NULL,
                    PRIMARY KEY(project, mode, model)
                )
            ''')
            key = project, mode
            previous = db.execute('''SELECT model,digest,state,reason,retry_at FROM gemini_attempts
                WHERE project=? AND mode=? AND operation=? ORDER BY id''', (*key, operation)).fetchall()
            if previous:
                last = previous[-1]
                if last['model'] != call.model or last['digest'] != digest:
                    return Result('held', 'operation_payload_conflict')
                if last['state'] == 'reserved':
                    return Result('held', 'in_flight_or_interrupted')
                if last['state'] == 'complete':
                    return Result('already_complete', 'operation_already_completed')
                if last['state'] == 'held':
                    return Result('held', last['reason'], last['retry_at'])
                if len(previous) >= max_attempts:
                    return Result('held', 'retry_exhausted')
                if last['retry_at'] > now:
                    return Result('wait', last['reason'], last['retry_at'])
            if live_cap is not None and db.execute('''SELECT COUNT(*) FROM gemini_attempts
                WHERE project=? AND mode=?''', key).fetchone()[0] >= live_cap:
                return Result('held', 'live_trial_limit')

            gates = []
            cooldown = db.execute('''SELECT until,reason FROM gemini_cooldown
                WHERE project=? AND mode=? AND model=?''', (*key, call.model)).fetchone()
            if cooldown and cooldown['until'] > now:
                gates.append((cooldown['until'], cooldown['reason']))
            for scope, cap in (('model', limits), ('project', shared)):
                if cap is None:
                    continue
                if estimate > cap.tpm:
                    return Result('held', scope + '_input_exceeds_tpm')
                where = 'project=? AND mode=?'
                args = key
                if scope == 'model':
                    where += ' AND model=?'
                    args += (call.model,)
                n = db.execute(f'SELECT COUNT(*) FROM gemini_attempts WHERE {where} AND pacific_day=?',
                               (*args, day)).fetchone()[0]
                if n >= cap.rpd:
                    gates.append((midnight, scope + '_rpd'))
                minute = db.execute(f'''SELECT started,MAX(estimated_input,COALESCE(actual_input,0))
                    FROM gemini_attempts WHERE {where} AND started>? ORDER BY started,id''',
                                    (*args, now - 60)).fetchall()
                until = minute_wait(minute, estimate, cap, now)
                if until > now:
                    gates.append((until, scope + '_rpm_or_tpm'))
            if gates:
                until, reason = max(gates)
                return Result('wait', reason, until)

            attempt = db.execute('''INSERT INTO gemini_attempts
                (project,mode,model,operation,digest,started,pacific_day,estimated_input,state,reason)
                VALUES (?,?,?,?,?,?,?,?,'reserved','reserved_before_request')''',
                                 (*key, call.model, operation, digest, now, day, estimate)).lastrowid
            return attempt, len(previous) + 1

    def finish(self, attempt, result, status, cooldown=None):
        observed = result.usage or {}
        with self.write() as db:
            db.execute('''UPDATE gemini_attempts SET state=?,reason=?,retry_at=?,http_status=?,finish_reason=?,
                actual_input=?,actual_output=?,actual_thinking=?,actual_total=? WHERE id=?''',
                       (result.state, result.reason, result.retry_at, status, result.finish_reason,
                        observed.get('input'), observed.get('output'), observed.get('thinking'),
                        observed.get('total'), attempt))
            if cooldown:
                until, reason = cooldown
                db.execute('''INSERT INTO gemini_cooldown
                    SELECT project,mode,model,?,? FROM gemini_attempts WHERE id=?
                    ON CONFLICT(project,mode,model) DO UPDATE SET until=excluded.until,reason=excluded.reason
                    WHERE excluded.until > gemini_cooldown.until''', (until, reason, attempt))

    def history(self):
        path, exists = checked_db(self.path)
        if not exists:
            return []
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            if not db.execute("""SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='gemini_attempts'""").fetchone():
                return []
            db.row_factory = sqlite3.Row
            finish = ('finish_reason' if 'finish_reason' in
                      {row[1] for row in db.execute('PRAGMA table_info(gemini_attempts)')}
                      else 'NULL AS finish_reason')
            return [dict(row) for row in db.execute(f'''SELECT project,mode,model,operation,started,pacific_day,
                estimated_input,actual_input,actual_output,actual_thinking,actual_total,state,reason,
                retry_at,http_status,{finish} FROM gemini_attempts ORDER BY id''')]
