"""DART-011B: parallel runner. v1 keeps sending; v2 only stores its own results (docs/DART-011-DESIGN.md).

Separation from v1 (checked by tests):
- no import of v1 runtime, AI, delivery or news modules (pipeline_runtime, ai_worker, ai_pipeline,
  dashboard_outbox, dashboard_sender, news_*); only the pure v1 filter functions in dart_monitor are used,
  so v2 keeps exactly the v1 target set;
- its own database (never analysis.sqlite3 / dashboard_outbox.sqlite3, never in the temp folder);
- its own Gemini key (DPAPI on Windows, a 600 file or an environment variable on Linux), never v1 settings;
- nothing is sent anywhere unless delivery is switched on (DART-012B, `delivery.py`): then a final grade is
  offered once to the v1 dashboard outbox table (INSERT OR IGNORE); there is no Telegram.

Flow per disclosure (DESIGN 2): v1 target filter -> earnings branch (queue, no AI) -> body from the public viewer
-> types -> correction link and diff (recorded only) -> Flash-Lite summary -> number trace -> Decision (criteria v4) ->
grade engine with the pinned policy v3. Each correction also gets the "correction + critical -> review" final as
a second, after-the-fact column. AI failures, budget exhaustion after 24 hours, unreadable bodies and inputs over
half the Flash-Lite TPM end as `review`; nothing is turned into `exclude` by a failure.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from tempfile import gettempdir
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree
from zoneinfo import ZoneInfoNotFoundError

from . import delivery as dl
from . import grade_engine as ge
from . import viewer_text as vt
from .correction_diff import summarize as diff_summarize, to_record as diff_record
from .correction_link import judge as judge_link
from .disclosure_type import RULES, classify as classify_type, split_title
from .earnings import Targets, classify as classify_earnings
from .gemini_budget import Limits, Result, minute_wait
from .gemini_contract import DECISION, FLASH, Response, flash_call, usage
from .gemini_trial import ENDPOINTS, _classify, _post
from .importance_eval import (CHOICES, CRITERIA_V4_SHA256, INSTRUCTIONS, PROMPT_VERSION_V3, PROMPT_VERSION_V4,
                              candidate_flags, candidate_numbers, decision_request_v3, load_criteria_v4)
from .number_trace import trace
from .replay import RSS_CREATOR
from .summary_eval import PROMPT, PROMPT_VERSION, digest, format_ok, prompt_for

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).with_name('fixtures')
APPLICATION_ID = 0x44523131  # DR11
FORMAT = 'dart011-parallel-v1'
POLICY_FILE = FIXTURES / 'dart008_engine_policy_v3.json'
POLICY_FILE_SHA256 = '918f32635e31d98d210bd1bf196daf99fe1b3c686388aca6b5226a362057aa32'
RULES_SHA256 = 'f220806f7a0925d3f8a7d3bc3a5f47fb6832f52fbedf32803a050a5afc11ca22'
SUMMARY_PROMPT_SHA256 = '6a3bad417907beefb5d0786a45983632f186272402ffc76a55a769b124bf7484'
DECISION_INSTRUCTIONS_SHA256 = '03ddcf10747413182da8c75050fbd7bdec87ed99dab06d6a22360ef6d7f7d259'
PROJECT = 'gen-lang-client-0052485930'      # the pi5dart Free project (AGENTS.md standing confirmation)
RESERVED_DB_NAMES = {'analysis.sqlite3', 'dashboard_outbox.sqlite3'}
KEY_ENV = 'DART_V2_GEMINI_API_KEY'
KEY_PATTERN = re.compile(r'[A-Za-z0-9_.-]{1,512}')
KEY_SOURCES = ('stored-key', 'file', 'env')
RSS_URL = 'https://dart.fss.or.kr/api/todayRSS.xml'
USER_AGENT = 'invest-monitor-dart-v2-parallel/1'
KST = timezone(timedelta(hours=9))
# Limits: provider limits from the standing confirmation; the daily cap per model is the task cap (DART-011B).
FLASH_LIMITS = Limits(15, 250_000, 500)
DECISION_LIMITS = Limits(200, 50_000, 10_000)
DAILY_CAP = {FLASH: 450, DECISION: 450}
INTERVAL = {FLASH: 15.0, DECISION: 10.0}
SUMMARY_TOKENS = 2048
LONG_INPUT = FLASH_LIMITS.tpm // 2           # estimated input over half the TPM -> review (input_over_tpm)
# DART-011C: a body longer than this is cut at a line boundary and only the front part is summarized.
# A setting (CLI --input-chars or DART_V2_INPUT_CHARS), not a pinned value; every run records the value it used.
DEFAULT_INPUT_CHARS = 30_000   # DART-011H: was 40,000
INPUT_CHARS_ENV = 'DART_V2_INPUT_CHARS'
CARRY_SECONDS = 24 * 3600
STAGE_ATTEMPTS = 2                            # transient provider failures per stage before review
BODY_ATTEMPTS = 3
DOC_GETS = 20   # requests one document may use in one run (main page included); more is body_too_large
GET_INTERVAL = 2.5
STOP_REASONS = {'authentication', 'permission', 'model_or_endpoint_unavailable', 'request_or_configuration',
                'unexpected_service_tier', 'output_tokens', 'invalid_transport_response'}
ACCEPTED_TIERS = {'standard', 'unspecified', 'service_tier_unspecified'}
FORBIDDEN_MODULES = ('pipeline_runtime', 'ai_worker', 'ai_pipeline', 'dashboard_outbox', 'dashboard_sender',
                     'news_scan', 'news_selection', 'news_cutover', 'news_monitor')
FINAL_STATES = ('not_target', 'excluded', 'earnings', 'graded')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS items (
    receipt TEXT PRIMARY KEY, source TEXT NOT NULL, title TEXT NOT NULL, creator TEXT, link TEXT,
    pub_original TEXT, collected_at REAL NOT NULL, company TEXT, groups TEXT, market INTEGER, types TEXT,
    is_correction INTEGER, state TEXT NOT NULL, reason TEXT, body_attempts INTEGER NOT NULL DEFAULT 0,
    flash_attempts INTEGER NOT NULL DEFAULT 0, decision_attempts INTEGER NOT NULL DEFAULT 0, updated REAL);
CREATE TABLE IF NOT EXISTS bodies (
    receipt TEXT PRIMARY KEY REFERENCES items(receipt), input TEXT NOT NULL, input_sha256 TEXT NOT NULL,
    chars INTEGER NOT NULL, sources TEXT, omitted TEXT, scope TEXT, read_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS relations (
    receipt TEXT PRIMARY KEY REFERENCES items(receipt), status TEXT NOT NULL, reason TEXT, original TEXT,
    family TEXT, original_family TEXT, diff TEXT, diff_available INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS summaries (
    receipt TEXT PRIMARY KEY REFERENCES items(receipt), state TEXT NOT NULL, reason TEXT, output TEXT,
    output_sha256 TEXT, request_sha256 TEXT, finish_reason TEXT, service_tier TEXT, usage TEXT, trace_counts TEXT,
    flags TEXT, numbers TEXT, input_chars INTEGER, sent_chars INTEGER, input_limit INTEGER, cut TEXT);
CREATE TABLE IF NOT EXISTS decisions (
    receipt TEXT PRIMARY KEY REFERENCES items(receipt), state TEXT NOT NULL, reason TEXT, choice TEXT,
    confidence REAL, probabilities TEXT, request_sha256 TEXT, usage TEXT, response TEXT, decided_at REAL);
CREATE TABLE IF NOT EXISTS grades (
    receipt TEXT PRIMARY KEY REFERENCES items(receipt), final_grade TEXT NOT NULL, final_with_rule TEXT NOT NULL,
    rule_applied INTEGER NOT NULL, model_grade TEXT, reasons TEXT, detail TEXT, confidence REAL,
    probabilities TEXT, annotations TEXT, policy_sha256 TEXT NOT NULL, engine_version TEXT NOT NULL,
    graded_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY, receipt TEXT NOT NULL, model TEXT NOT NULL, started REAL NOT NULL,
    pacific_day TEXT NOT NULL, estimated_input INTEGER NOT NULL, state TEXT NOT NULL, reason TEXT,
    http_status INTEGER, elapsed_ms INTEGER, actual_input INTEGER);
CREATE TABLE IF NOT EXISTS gets (
    id INTEGER PRIMARY KEY, at REAL NOT NULL, method TEXT NOT NULL, url TEXT NOT NULL, status INTEGER,
    bytes INTEGER, purpose TEXT);
CREATE TABLE IF NOT EXISTS gaps (
    id INTEGER PRIMARY KEY, detected_at REAL NOT NULL, day TEXT NOT NULL, last_link TEXT, reason TEXT NOT NULL,
    recovered_at REAL, recovered_count INTEGER, list_total INTEGER);
CREATE TABLE IF NOT EXISTS recoveries (
    day TEXT PRIMARY KEY, at REAL NOT NULL, total INTEGER, pages INTEGER, requests INTEGER, added INTEGER,
    state TEXT NOT NULL, reason TEXT);
CREATE TABLE IF NOT EXISTS day_checks (day TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS earnings_queue (receipt TEXT PRIMARY KEY REFERENCES items(receipt), info TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, started REAL NOT NULL, finished REAL, mode TEXT NOT NULL, key_source TEXT,
    project TEXT NOT NULL, pins TEXT NOT NULL, result TEXT);
'''


# --- time ---

def _nth_sunday(year, month, n):
    first = date(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def pacific_day(now):
    """(Pacific date, next Pacific midnight as epoch) without a time zone database (US rule since 2007)."""
    utc = datetime.fromtimestamp(now, timezone.utc)
    year = utc.year
    dst_start = datetime.combine(_nth_sunday(year, 3, 2), datetime.min.time(), timezone.utc) + timedelta(hours=10)
    dst_end = datetime.combine(_nth_sunday(year, 11, 1), datetime.min.time(), timezone.utc) + timedelta(hours=9)
    offset = timedelta(hours=-7 if dst_start <= utc < dst_end else -8)
    local = utc + offset
    midnight_local = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), timezone.utc)
    nxt = midnight_local - offset
    # The next midnight may fall on the other side of a DST change: recompute its offset once.
    probe = nxt + timedelta(hours=1)
    probe_offset = timedelta(hours=-7 if dst_start <= probe < dst_end else -8)
    return local.date().isoformat(), (midnight_local - probe_offset).timestamp()


def kst_text(epoch):
    return None if epoch is None else datetime.fromtimestamp(epoch, KST).isoformat(timespec='seconds')


def kst_day(epoch):
    return datetime.fromtimestamp(epoch, KST).date().isoformat()


def utc_text(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


# --- paths, keys and pins ---

def default_dir():
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local') / 'invest-monitor' / 'dart011'
    return Path.home() / '.local' / 'state' / 'invest-monitor-v2'


def default_db():
    return default_dir() / 'parallel.sqlite3'


def default_key_file():
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local') / 'invest-monitor-v2' / 'gemini.key'
    return Path.home() / '.config' / 'invest-monitor-v2' / 'gemini.key'


def _unsafe(info, *, directory):
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    reparse = getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
    return not kind(info.st_mode) or reparse or (not directory and info.st_nlink != 1)


def _node(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if _unsafe(info, directory=directory):
        raise ValueError(f'unsafe path (link or unexpected type): {path.name}')
    return True


def _inside(child, parent):
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def v1_area(folder):
    """True for a folder that holds or is the v1 state/config: v1 DB names present, or .../state|.config/invest-monitor."""
    folder = Path(folder)
    if folder.name == 'invest-monitor' and folder.parent.name in ('state', '.config'):
        return True
    return any((folder / name).exists() for name in RESERVED_DB_NAMES)


def checked_db(path, *, temp_root=None):
    """(path, exists) after the DART-011B path rules: own name, not a v1 name or folder, not in the temp folder."""
    path = Path(path)
    if path.name.casefold() in RESERVED_DB_NAMES:
        raise ValueError('v1 database names are forbidden')
    if not re.fullmatch(r'[A-Za-z0-9_-]+\.sqlite3', path.name):
        raise ValueError('database file name must be letters, digits, _ or - before .sqlite3')
    temp = Path(temp_root or gettempdir()).resolve()
    parent = path.parent.resolve()
    if _inside(parent, temp):
        raise ValueError('the parallel database must not be in the temp folder')
    if v1_area(parent):
        raise ValueError('the parallel database must not share a folder with v1 state or settings')
    if parent.exists():
        _node(parent, directory=True)
    exists = _node(parent / path.name)
    for suffix in ('-journal', '-wal', '-shm'):
        _node(parent / (path.name + suffix))
    if exists:
        with (parent / path.name).open('rb') as f:
            header = f.read(72)
        if not header.startswith(b'SQLite format 3\0') or int.from_bytes(header[68:72], 'big') != APPLICATION_ID:
            raise ValueError('existing file is not a DART-011 parallel database')
    return parent / path.name, exists


def load_key(source, *, key_file=None, environ=None):
    """The Gemini key from DPAPI (Windows), a private file or the environment. The value is never logged."""
    environ = os.environ if environ is None else environ
    if source == 'stored-key':
        from .trial_key import load_key as dpapi_key
        key = dpapi_key()
    elif source == 'env':
        key = environ.get(KEY_ENV, '').strip()
    elif source == 'file':
        path = Path(key_file) if key_file else default_key_file()
        if v1_area(path.parent):
            raise ValueError('the key file must not be in the v1 settings folder')
        if not _node(path):
            raise FileNotFoundError('key file missing')
        if os.name != 'nt' and path.lstat().st_mode & 0o077:
            raise ValueError('key file must be readable by its owner only (chmod 600)')
        raw = path.read_bytes()[:1025]
        if len(raw) > 1024:
            raise ValueError('key file too long')
        key = raw.decode('ascii', errors='strict').strip()
    else:
        raise ValueError('unknown key source')
    if not KEY_PATTERN.fullmatch(key or ''):
        raise ValueError('key missing or invalid')
    return key


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def pins():
    """Check every pinned input; any mismatch stops the run before anything is read or called."""
    raw = POLICY_FILE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != POLICY_FILE_SHA256:
        raise ValueError('policy v3 file differs from the pinned file')
    policy = ge.validate_policy(json.loads(raw))
    if policy['version'] != 'dart008-policy-v3-provisional':
        raise ValueError('pinned policy is not v3')
    if file_hash(RULES) != RULES_SHA256:
        raise ValueError('type rules differ from the pinned rules')
    criteria = load_criteria_v4()   # DART-012B: Decision criteria v4 (v3 file kept for comparison/rollback)
    if digest(PROMPT) != SUMMARY_PROMPT_SHA256 or PROMPT_VERSION != 'dart005-summary-v1':
        raise ValueError('summary prompt differs from the pinned prompt')
    decision_text = INSTRUCTIONS + '\n' + json.dumps(CHOICES, ensure_ascii=False, sort_keys=True)
    if digest(decision_text) != DECISION_INSTRUCTIONS_SHA256 or PROMPT_VERSION_V3 != 'dart007-decision-v3':
        raise ValueError('decision instructions differ from the pinned instructions')
    return {'policy': policy, 'criteria': criteria,
            'record': {'format': FORMAT, 'policy_file_sha256': POLICY_FILE_SHA256,
                       'policy_sha256': ge.policy_sha256(policy), 'policy_version': policy['version'],
                       'engine_version': ge.ENGINE_VERSION, 'rules_sha256': RULES_SHA256,
                       'criteria_sha256': CRITERIA_V4_SHA256, 'summary_prompt': PROMPT_VERSION,
                       'summary_prompt_sha256': SUMMARY_PROMPT_SHA256, 'decision_prompt': PROMPT_VERSION_V4,
                       'decision_instructions_sha256': DECISION_INSTRUCTIONS_SHA256,
                       'daily_cap': DAILY_CAP, 'models': [FLASH, DECISION]}}


# --- store ---

class Store:
    def __init__(self, path, *, temp_root=None):
        self.temp_root = temp_root
        self.path, _ = checked_db(path, temp_root=temp_root)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != 'nt':
            os.chmod(self.path.parent, 0o700)
        with self.db() as db:
            db.executescript(SCHEMA + dl.SCHEMA)
            added = {'summaries': (('input_chars', 'INTEGER'), ('sent_chars', 'INTEGER'),   # DART-011C
                                   ('input_limit', 'INTEGER'), ('cut', 'TEXT'),
                                   ('input_complete', 'INTEGER')),                          # DART-011H
                     'bodies': (('complete', 'INTEGER'),),                                  # DART-011H
                     'gets': (('location', 'TEXT'),)}                                       # DART-011H
            for table, wanted in added.items():
                columns = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
                for name, kind in wanted:
                    if name not in columns:   # databases made before the column existed
                        db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {kind}')

    @contextmanager
    def db(self):
        checked_db(self.path, temp_root=self.temp_root)
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            db.execute(f'PRAGMA application_id = {APPLICATION_ID}')
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def get(self, key, default=None):
        with self.db() as db:
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value, db=None):
        if db is None:
            with self.db() as conn:
                return self.put(key, value, conn)
        db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, json.dumps(value, ensure_ascii=False)))

    def rows(self, sql, args=()):
        with self.db() as db:
            return [dict(r) for r in db.execute(sql, args)]


@contextmanager
def run_lock(store, now, stale=3600):
    """One run at a time (a timer must not overlap a slow run). A lock older than `stale` seconds is replaced."""
    with store.db() as db:
        row = db.execute("SELECT value FROM meta WHERE key='lock'").fetchone()
        if row and now - json.loads(row[0])['at'] < stale:
            raise RuntimeError('another run holds the lock')
        store.put('lock', {'at': now, 'pid': os.getpid()}, db)
    try:
        yield
    finally:
        with store.db() as db:
            db.execute("DELETE FROM meta WHERE key='lock'")


# --- v1 target rules (pure v1 functions, read only) ---

def _read_list(path):
    return [x.strip() for x in Path(path).read_text(encoding='utf-8').splitlines() if x.strip()]


V1_ROOT_ENV = 'DART_V2_V1_ROOT'
V1_MODULES = ('dart_monitor/disclosure_filters.py', 'dart_monitor/disclosure_targets.py')
V1_LISTS = ('dart_monitor/companies_BAMK_BL.txt', 'dart_monitor/companies_JM.txt',
            'dart_monitor/companies_ChemHold.txt', 'dart_monitor/exclude_keywords.txt',
            'DASHBOARD_COMPANIES.json', 'DASHBOARD_COMPANY_ALIASES.json')


def v1_root(value=None, environ=None):
    """Where the v1 list files are read: explicit value, else DART_V2_V1_ROOT, else this checkout.

    On the Pi this is the deployed v1 checkout, so v2 keeps exactly the target set v1 runs with even when the
    v2 checkout is on another branch. Only list files are read there; nothing is imported from it.
    """
    environ = os.environ if environ is None else environ
    return Path(value or environ.get(V1_ROOT_ENV) or ROOT)


def v1_module_differences(root):
    """V1 filter modules whose bytes differ between this checkout (imported) and `root` (v1, deployed)."""
    return [name for name in V1_MODULES if Path(root) != ROOT and
            (ROOT / name).read_bytes() != (Path(root) / name).read_bytes()]


class V1Rules:
    """The v1 collection filter (pipeline_runtime.dart_step) and pre-AI exclusions, using v1's own pure functions."""

    def __init__(self, root=ROOT):
        if v1_module_differences(root):
            raise ValueError('v1 filter modules differ between the v2 checkout and the v1 root')
        self.root = Path(root)
        from dart_monitor.disclosure_filters import excluded_title_reason, reporting_company, subsidiary_decision
        from dart_monitor.disclosure_targets import matches_group
        self._excluded_title, self._reporting, self._subsidiary = excluded_title_reason, reporting_company, subsidiary_decision
        self._matches = matches_group
        root = Path(root)
        folder = root / 'dart_monitor'
        self.groups = {g: _read_list(folder / f) for g, f in (('BAMK_BL', 'companies_BAMK_BL.txt'),
                                                             ('JM', 'companies_JM.txt'),
                                                             ('ChemHold', 'companies_ChemHold.txt'))}
        self.excludes = _read_list(folder / 'exclude_keywords.txt')
        self.aliases = json.loads((root / 'DASHBOARD_COMPANY_ALIASES.json').read_text(encoding='utf-8'))
        self.companies = self._universe(root)
        self.targets = self._earnings_targets()

    def _universe(self, root):
        # Same rows as v1 news_scan.universe (not imported: news modules are off limits).
        canonical = {n: c['name'] for c in self.aliases['companies'] for n in [c['name'], *c['aliases']]}
        catalog = {c['name']: c for c in json.loads((root / 'DASHBOARD_COMPANIES.json')
                                                    .read_text(encoding='utf-8'))['companies']}
        rows = {}
        for name in self.groups['BAMK_BL'] + self.groups['JM']:
            row = catalog[canonical.get(name, name)]
            if not row.get('stock_code'):
                raise ValueError('universe code missing')
            rows.setdefault(row['stock_code'], row)
        return list(rows.values())

    def _earnings_targets(self):
        alias = {c['name']: c for c in self.aliases['companies']}
        out = []
        for c in self.companies:
            extra = alias.get(c['name'], {})
            names = [n for n in [*extra.get('aliases', []), extra.get('legal_name')] if n and n != c['name']]
            row = {'company_id': c['stock_code'], 'name': c['name'], 'aliases': sorted(set(names))}
            if re.fullmatch(r'[0-9A-Z]{6}', c['stock_code'] or ''):
                row['stock_code'] = c['stock_code']
            if re.fullmatch(r'[0-9]{8}', c.get('dart_corp_code') or ''):
                row['dart_corp_code'] = c['dart_corp_code']
            out.append(row)
        return Targets(out)

    def judge(self, title_original, creator):
        """{'state': 'target'|'not_target'|'excluded', 'reason', 'company', 'groups', 'market', 'title'}."""
        title = re.sub(r'^\([^)]+\)\s*', '', title_original or '').strip()
        base = {'company': None, 'groups': [], 'market': False, 'title': title}
        if not title or any(x in title for x in self.excludes):
            return dict(base, state='not_target', reason='v1_exclude_keyword')
        if '증권' in title and any(x in title for x in ('증권발행', '투자설명', '일괄신고')):
            return dict(base, state='not_target', reason='v1_securities_filing')
        company = self._reporting(title)
        submitter = creator or ''
        market = '유가증권시장' in submitter or '코스닥시장' in submitter
        groups = [g for g, names in self.groups.items() if self._matches(names, company, submitter.strip(), market)]
        base.update(company=company, groups=groups, market=market)
        if not ('JM' in groups or 'BAMK_BL' in groups):
            return dict(base, state='not_target', reason='v1_group')
        exclusion = self._excluded_title(title, company)
        if exclusion:
            return dict(base, state='excluded', reason=exclusion)
        return dict(base, state='target', reason=None)

    def subsidiary(self, title, body, company):
        return self._subsidiary(title, body, company, self.companies, self.aliases)

    def earnings(self, receipt, title_original, creator):
        item = {'item_key': f'dart:{receipt}', 'receipt_no': receipt, 'title_original': title_original,
                'creator_original': creator}
        return classify_earnings(item, self.targets)


# --- collection ---

def parse_rss(content):
    root = ElementTree.fromstring(content)
    if root.tag != 'rss' or len(root.findall('channel')) != 1:
        raise ValueError('invalid RSS structure')
    out = []
    for item in root.find('channel').findall('item'):
        out.append({'title': item.findtext('title') or '', 'creator': item.findtext(RSS_CREATOR) or '',
                    'link': item.findtext('link') or '', 'pub': item.findtext('pubDate')})
    return out


def rss_receipt(link):
    """The receipt number as v1 reads it (`rcpNo=` anywhere in the link), limited to exactly 14 digits."""
    match = re.search(r'rcpNo=(\d+)', link or '')
    return match[1] if match and len(match[1]) == 14 else None


def add_item(db, receipt, *, source, title, creator, link, pub, now):
    return db.execute('''INSERT OR IGNORE INTO items (receipt, source, title, creator, link, pub_original,
        collected_at, state, updated) VALUES (?,?,?,?,?,?,?,'new',?)''',
                      (receipt, source, title, creator, link, pub, now, now)).rowcount


def collect(store, content, now, *, live):
    """Items newer than the stored boundary link. Live: the first run only sets the boundary (as v1 does)."""
    entries = parse_rss(content)
    out = {'read': len(entries), 'added': 0, 'skipped_no_receipt': 0, 'gap': False, 'initialized': False}
    if not entries:
        return out
    with store.db() as db:
        row = db.execute("SELECT value FROM meta WHERE key='last_link'").fetchone()
        last = json.loads(row[0]) if row else None
        if last is None and live:
            store.put('last_link', entries[0]['link'], db)
            out['initialized'] = True
            return out
        new = []
        for entry in entries:
            if entry['link'] == last:
                break
            new.append(entry)
        if last is not None and len(new) == len(entries):
            db.execute('INSERT INTO gaps (detected_at, day, last_link, reason) VALUES (?,?,?,?)',
                       (now, kst_day(now), last, 'previous_link_not_in_feed'))
            out['gap'] = True
        for entry in reversed(new):
            receipt = rss_receipt(entry['link'])
            if not receipt:
                out['skipped_no_receipt'] += 1
                continue
            out['added'] += add_item(db, receipt, source='rss', title=entry['title'], creator=entry['creator'],
                                     link=entry['link'], pub=entry['pub'], now=now)
        store.put('last_link', entries[0]['link'], db)
    return out


def recover_day(store, day, read_list, now):
    """Fill one KST day from the public daily list; new receipts are marked `recovered`."""
    try:
        listing = read_list(day)
    except vt.ReadError as exc:
        with store.db() as db:
            db.execute('INSERT OR REPLACE INTO recoveries VALUES (?,?,?,?,?,?,?,?)',
                       (day, now, None, None, None, 0, 'failed', exc.reason))
        return {'day': day, 'state': 'failed', 'reason': exc.reason}
    added = 0
    with store.db() as db:
        for row in listing['rows']:
            link = vt.main_url(row['receipt'])
            added += add_item(db, row['receipt'], source='recovered', title=f"{row['company']} - {row['title']}",
                              creator=row['filer'], link=link, pub=f"{row['date']} {row['time']}", now=now)
        db.execute('INSERT OR REPLACE INTO recoveries VALUES (?,?,?,?,?,?,?,?)',
                   (day, now, listing['total'], listing['pages'], listing['requests'], added, 'done', None))
        db.execute('UPDATE gaps SET recovered_at=?, recovered_count=?, list_total=? WHERE day=? AND recovered_at IS NULL',
                   (now, added, listing['total'], day))
        if now >= day_check_due(day):   # read late enough to stand for the whole-day check of that day
            db.execute('INSERT OR IGNORE INTO day_checks VALUES (?,?)', (day, now))
    return {'day': day, 'state': 'done', 'total': listing['total'], 'requests': listing['requests'], 'added': added}


def day_check_due(day, after_hour=19.5):
    """Epoch time of 19:30 KST on `day`: a daily-list read from then on counts as that day's whole-day check."""
    start = datetime.fromisoformat(day).replace(tzinfo=KST)
    return (start + timedelta(hours=after_hour)).timestamp()


def days_to_recover(store, now, after_hour=19.5):
    """Days with an open gap (even if already recovered once that day), plus today once after 19:30 KST.

    The whole-day check is recorded on its own (`day_checks`), so an earlier gap recovery on the same day does
    not stand in for it, and it runs at most once per day."""
    days = {r['day'] for r in store.rows('SELECT day FROM gaps WHERE recovered_at IS NULL')}
    checked = {r['day'] for r in store.rows('SELECT day FROM day_checks')}
    local = datetime.fromtimestamp(now, KST)
    today = local.date().isoformat()
    if local.weekday() < 5 and local.hour + local.minute / 60 >= after_hour and today not in checked:
        days.add(today)
    return sorted(days)


# --- per-item steps ---

def filter_new(store, rules, now):
    counts = {}
    for item in store.rows("SELECT * FROM items WHERE state='new' ORDER BY collected_at, receipt"):
        verdict = rules.judge(item['title'], item['creator'])
        state, reason = verdict['state'], verdict['reason']
        types = classify_type(verdict['title'] or item['title'])
        correction = split_title(verdict['title'] or item['title'])[2]
        if state == 'target':
            earnings_state, earnings_reason, values = rules.earnings(item['receipt'], item['title'], item['creator'])
            if earnings_state == 'queued':
                state, reason = 'earnings', earnings_reason
            else:
                state = 'body'
        with store.db() as db:
            db.execute('''UPDATE items SET state=?, reason=?, company=?, groups=?, market=?, types=?, is_correction=?,
                updated=? WHERE receipt=?''', (state, reason, verdict['company'], json.dumps(verdict['groups']),
                                               int(verdict['market']), json.dumps(types), int(correction), now,
                                               item['receipt']))
            if state == 'earnings':
                db.execute('INSERT OR REPLACE INTO earnings_queue VALUES (?,?)', (item['receipt'], json.dumps(
                    {'company_id': values[2], 'company': values[3], 'kind': values[6], 'basis': values[7],
                     'correction': values[8]}, ensure_ascii=False)))
        counts[state] = counts.get(state, 0) + 1
    return counts


def grade_review(store, receipt, detail, now, pinned):
    """Final `review` through the engine (R1, ai_unavailable) with the reason of the failure kept in `detail`."""
    item = store.rows('SELECT * FROM items WHERE receipt=?', (receipt,))[0]
    engine = ge.EngineInput(receipt_no=receipt, company=item['company'] or '', title=item['title'],
                            types=tuple(json.loads(item['types'] or '["other"]')),
                            is_correction=bool(item['is_correction']), summary_state='missing',
                            decision={'state': 'missing'}, meta={'detail': detail})
    _store_grade(store, engine, ge.evaluate(engine, pinned['policy']), detail, now)


def _store_grade(store, engine, result, detail, now):
    rule = bool(engine.is_correction and result.model_grade == 'critical')
    with store.db() as db:
        db.execute('INSERT OR REPLACE INTO grades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (engine.receipt_no, result.final_grade, 'review' if rule else result.final_grade, int(rule),
                    result.model_grade, json.dumps(list(result.reasons)), detail, result.confidence,
                    None if result.probabilities is None else json.dumps(result.probabilities),
                    json.dumps(result.annotations, ensure_ascii=False), result.policy_sha256, result.engine_version,
                    now))
        db.execute("UPDATE items SET state='graded', reason=?, updated=? WHERE receipt=?",
                   (detail or result.final_grade, now, engine.receipt_no))


def read_body(store, rules, reader, family_reader, item, now, pinned):
    """Body, subsidiary exclusion, and for a correction the two-way link and the diff (recorded only)."""
    receipt = item['receipt']
    try:
        doc = reader(receipt)
    except vt.ReadError as exc:
        if exc.reason == 'request_cap':   # this run's request cap: nothing was tried for it, so no attempt is used
            with store.db() as db:
                db.execute('UPDATE items SET reason=?, updated=? WHERE receipt=?', (exc.reason, now, receipt))
            return 'body_deferred'
        if exc.reason == 'body_too_large':   # needs more requests than one document may use: review, not exclude
            grade_review(store, receipt, 'body_too_large', now, pinned)
            return 'body_too_large'
        with store.db() as db:
            db.execute('UPDATE items SET body_attempts=body_attempts+1, reason=?, updated=? WHERE receipt=?',
                       (exc.reason, now, receipt))
        if item['body_attempts'] + 1 >= BODY_ATTEMPTS:
            grade_review(store, receipt, 'body_unavailable', now, pinned)
            return 'body_unavailable'
        return 'body_retry'
    text = doc['input']
    with store.db() as db:
        db.execute('''INSERT OR REPLACE INTO bodies (receipt, input, input_sha256, chars, sources, omitted, scope,
            read_at, complete) VALUES (?,?,?,?,?,?,?,?,?)''',
                   (receipt, text, digest(text), len(text), json.dumps(doc['sources']),
                    json.dumps(doc['omitted']), doc['scope'], now, int(doc.get('complete', True))))
    title = rules.judge(item['title'], item['creator'])['title']
    decision = rules.subsidiary(title, text, item['company'] or '')
    if decision['exclude']:
        with store.db() as db:
            db.execute("UPDATE items SET state='excluded', reason=?, updated=? WHERE receipt=?",
                       (decision['reason'], now, receipt))
        return 'excluded'
    if item['is_correction']:
        family = dict(doc['family'], evidence=dict(doc['family_evidence'], read_at=now))
        originals = [v['receipt'] for v in family.get('versions', []) if not v['is_correction']]
        original_family = None
        if not family.get('error') and len(originals) == 1 and family_reader is not None:
            try:
                parsed, evidence = family_reader(originals[0])
                original_family = dict(parsed, evidence=dict(evidence, read_at=now))
            except vt.ReadError:
                original_family = None
        link = judge_link(receipt, family, original_family)
        diff = diff_summarize(text)
        with store.db() as db:
            db.execute('INSERT OR REPLACE INTO relations VALUES (?,?,?,?,?,?,?,?)',
                       (receipt, link['status'], link['reason'], link['original'], json.dumps(family),
                        json.dumps(original_family), json.dumps(diff_record(diff), ensure_ascii=False),
                        int(diff['rows'] is not None)))
    with store.db() as db:
        db.execute("UPDATE items SET state='summary', reason=NULL, updated=? WHERE receipt=?", (now, receipt))
    return 'prepared'


def case_of(store, item):
    body = store.rows('SELECT * FROM bodies WHERE receipt=?', (item['receipt'],))[0]
    title = re.sub(r'^\([^)]+\)\s*', '', item['title'])
    parts = re.split(r'\s+[-–—]\s+', title, maxsplit=1)
    return {'receipt': item['receipt'], 'company': item['company'] or parts[0],
            'title': parts[1] if len(parts) == 2 else title, 'input': body['input'],
            'input_sha256': body['input_sha256'], 'complete': body['complete'] != 0}


# --- calls ---

class Halt(Exception):
    """Calls end for this run (stop flag, pause, daily cap or the run's own call cap)."""


def call_state(store, now):
    stop = store.get('stop')
    if stop:
        return 'stopped'
    if now < store.get('pause_until', 0):
        return 'paused'
    return None


def reserve(store, model, receipt, call, now, run_caps):
    """None, ('wait', seconds), or a reason that ends calls for this run. Writes one 'reserved' row."""
    with store.db() as db:
        if db.execute("SELECT 1 FROM calls WHERE state='reserved'").fetchone():
            return 'uncertain_reservation'
        last = db.execute('SELECT MAX(started) FROM calls WHERE model=?', (model,)).fetchone()[0]
        if last is not None and now - last < INTERVAL[model]:
            return ('wait', INTERVAL[model] - (now - last) + 0.1)
        day, _ = pacific_day(now)
        used = db.execute('SELECT COUNT(*) FROM calls WHERE model=? AND pacific_day=?', (model, day)).fetchone()[0]
        limits = FLASH_LIMITS if model == FLASH else DECISION_LIMITS
        if used >= min(DAILY_CAP[model], limits.rpd):
            return 'daily_cap'
        if run_caps is not None and run_caps.get(model, 0) <= 0:
            return 'run_cap'
        window = db.execute('''SELECT started, MAX(estimated_input, COALESCE(actual_input, 0)) FROM calls
            WHERE model=? AND started>? ORDER BY started''', (model, now - 60)).fetchall()
        until = minute_wait(window, call.estimated_input, limits, now)
        if until > now:
            return ('wait', until - now + 0.1)
        db.execute('''INSERT INTO calls (receipt, model, started, pacific_day, estimated_input, state)
            VALUES (?,?,?,?,?,'reserved')''', (receipt, model, now, day, call.estimated_input))
        column = 'flash_attempts' if model == FLASH else 'decision_attempts'
        db.execute(f'UPDATE items SET {column}={column}+1 WHERE receipt=?', (receipt,))
    if run_caps is not None:
        run_caps[model] -= 1
    return None


def recover_reservations(store, now):
    """A reservation left by a stopped process: provider use is unknown, so it stays counted."""
    with store.db() as db:
        return db.execute("UPDATE calls SET state='unknown_after_restart', reason='interrupted' "
                          "WHERE state='reserved'").rowcount


def send(store, transport, model, receipt, call, clock):
    """One reserved call -> (kind, payload). kind: answer | held | transient | stop."""
    start = time.monotonic()
    status = tier = None
    actual = {}
    try:
        response = transport(ENDPOINTS[model], call.body)
    except (URLError, OSError, HTTPException) as exc:
        timeout = isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError)
        kind, reason, payload = 'transient', 'timeout' if timeout else 'network_error', None
    else:
        if not isinstance(response, Response):
            kind, reason, payload = 'stop', 'invalid_transport_response', None
        else:
            status = response.status
            try:
                result, cooldown = _classify(call, response, clock(), 60)
            except ZoneInfoNotFoundError:
                # Only the daily-quota 429 path needs a time zone database; the Pacific midnight is computed here.
                until = max(clock() + 60, pacific_day(clock())[1])
                result, cooldown = Result('retry', 'provider_daily_quota', until), (until, 'provider_daily_quota')
            actual = result.usage or usage(model, response.data) or {}
            reason, payload = result.reason, (result, response)
            if model == FLASH and status == 200:
                tier = _tier(response.data)
            if reason in ('provider_daily_quota', 'provider_rate_limit'):
                kind = 'transient'
                store.put('pause_until', cooldown[0] if cooldown else clock() + 60)
                store.put('pause_reason', reason)
            elif reason in STOP_REASONS:
                kind = 'stop'
            elif reason == 'blocked_content':
                kind = 'held'
            elif status != 200:
                kind = 'transient'
            elif model == FLASH and tier not in ACCEPTED_TIERS:
                kind, reason = 'stop', 'unexpected_service_tier'
            elif model == DECISION and usage(DECISION, response.data).get('output', 0) != 0:
                kind, reason = 'stop', 'output_tokens'
            elif result.state == 'complete':
                kind = 'answer'
            else:
                kind = 'held'
    elapsed = round((time.monotonic() - start) * 1000)
    with store.db() as db:
        db.execute('''UPDATE calls SET state=?, reason=?, http_status=?, elapsed_ms=?, actual_input=?
            WHERE receipt=? AND model=? AND state='reserved' ''',
                   ('done' if kind in ('answer', 'held') else kind, reason, status, elapsed, actual.get('input'),
                    receipt, model))
        if kind == 'stop':
            store.put('stop', {'reason': reason, 'at': clock(), 'model': model, 'http_status': status}, db)
    return kind, reason, payload, tier, actual


def _tier(data):
    metadata = data.get('usageMetadata') if isinstance(data, dict) else None
    if not isinstance(metadata, dict) or metadata.get('serviceTier') is None:
        return None
    raw = metadata['serviceTier']
    return raw.casefold() if isinstance(raw, str) else 'unknown'


def _answer_text(data):
    candidates = data.get('candidates') if isinstance(data, dict) else None
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        return None
    parts = (candidates[0].get('content') or {}).get('parts')
    if not isinstance(parts, list):
        return None
    return ''.join(p['text'] for p in parts if isinstance(p, dict) and not p.get('thought')
                   and isinstance(p.get('text'), str)).strip() or None


def _call(store, transport, model, item, call, env):
    """Reserve (waiting for the interval or minute window) and send. Raises Halt when calls end for this run."""
    while True:
        now = env['clock']()
        state = call_state(store, now)
        if state:
            raise Halt(state)
        answer = reserve(store, model, item['receipt'], call, now, env.get('run_caps'))
        if answer is None:
            break
        if isinstance(answer, tuple):
            env['sleep'](answer[1])
            continue
        raise Halt(answer)
    return send(store, transport, model, item['receipt'], call, env['clock'])


def _transient(store, item, model, now, pinned):
    column = 'flash_attempts' if model == FLASH else 'decision_attempts'
    attempts = store.rows(f'SELECT {column} AS n FROM items WHERE receipt=?', (item['receipt'],))[0]['n']
    if attempts >= STAGE_ATTEMPTS:
        grade_review(store, item['receipt'], 'provider_error', now, pinned)
        return 'review'
    return 'retry'


def input_limit(value=None, environ=None):
    """The front-part limit in characters: explicit value, else the environment, else 30,000."""
    environ = os.environ if environ is None else environ
    raw = value if value is not None else environ.get(INPUT_CHARS_ENV) or DEFAULT_INPUT_CHARS
    limit = int(raw)
    if not 1_000 <= limit <= 400_000:
        raise ValueError('input limit must be 1,000-400,000 characters')
    return limit


def cut_input(text, limit):
    """(front part, how it was cut). Unchanged up to `limit`; longer text ends at the last line break within
    `limit` ('line'), or at `limit` itself ('char') when that line break would keep less than half of `limit`
    (one very long line would otherwise throw most of the front part away)."""
    if len(text) <= limit:
        return text, None
    front = text[:limit]
    end = front.rfind('\n')
    if end >= limit // 2:
        return front[:end].rstrip('\n'), 'line'
    return front, 'char'


def sent_case(store, item):
    """The case as summarized: the stored body cut to the length that was sent (the whole body if not cut)."""
    case = case_of(store, item)
    row = store.rows('SELECT sent_chars FROM summaries WHERE receipt=?', (item['receipt'],))
    if row and row[0]['sent_chars'] is not None and row[0]['sent_chars'] < len(case['input']):
        case = dict(case, input=case['input'][:row[0]['sent_chars']])
    return case


def summarize_item(store, transport, item, env, pinned):
    full = case_of(store, item)
    limit = env.get('input_chars') or DEFAULT_INPUT_CHARS
    sent, cut = cut_input(full['input'], limit)
    case = dict(full, input=sent)
    # input_chars: characters read; input_complete 0 means the rest of the document was not read (length unknown)
    sizes = {'input_chars': len(full['input']), 'sent_chars': len(sent), 'input_limit': limit, 'cut': cut,
             'input_complete': int(full.get('complete', True))}
    call = flash_call(prompt_for(case), max_output_tokens=SUMMARY_TOKENS)
    now = env['clock']()
    if call.estimated_input > LONG_INPUT:
        with store.db() as db:
            db.execute('''INSERT OR REPLACE INTO summaries (receipt, state, reason, request_sha256, input_chars,
                sent_chars, input_limit, cut, input_complete) VALUES (:receipt, 'skipped', 'input_over_tpm', :request,
                :input_chars, :sent_chars, :input_limit, :cut, :input_complete)''', dict(sizes, receipt=item['receipt'],
                                                          request=hashlib.sha256(call.body).hexdigest()))
        grade_review(store, item['receipt'], 'input_over_tpm', now, pinned)
        return 'input_over_tpm'
    kind, reason, payload, tier, actual = _call(store, transport, FLASH, item, call, env)
    now = env['clock']()
    if kind == 'stop':
        raise Halt(reason)
    if kind == 'transient':
        return _transient(store, item, FLASH, now, pinned)
    result, response = payload
    output = _answer_text(response.data)
    state = 'summarized' if kind == 'answer' and format_ok(output) else 'held'
    if kind == 'answer' and state == 'held':
        reason = 'output_format'
    counts = numbers = flags = None
    if state == 'summarized':
        traced = trace(output, case['input'])
        counts, flags = traced['counts'], candidate_flags(case, output)
        numbers = candidate_numbers(case, output)
    with store.db() as db:
        db.execute('INSERT OR REPLACE INTO summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (item['receipt'], state, reason, output, digest(output) if output else None,
                    hashlib.sha256(call.body).hexdigest(), result.finish_reason, tier, json.dumps(actual),
                    json.dumps(counts), json.dumps(flags), json.dumps(numbers, ensure_ascii=False),
                    sizes['input_chars'], sizes['sent_chars'], sizes['input_limit'], sizes['cut'],
                    sizes['input_complete']))
        if state == 'summarized':
            db.execute("UPDATE items SET state='decision', updated=? WHERE receipt=?", (now, item['receipt']))
    if state != 'summarized':
        grade_review(store, item['receipt'], 'summary_held', now, pinned)
    return state


def decide_item(store, transport, item, env, pinned):
    case = case_of(store, item)
    summary = store.rows('SELECT * FROM summaries WHERE receipt=?', (item['receipt'],))[0]
    numbers = [tuple(x) for x in json.loads(summary['numbers'] or '[]')]
    types = json.loads(item['types'] or '["other"]')
    call = decision_request_v3(case, summary['output'], numbers, types, pinned['criteria'])
    kind, reason, payload, _, actual = _call(store, transport, DECISION, item, call, env)
    now = env['clock']()
    if kind == 'stop':
        raise Halt(reason)
    if kind == 'transient':
        return _transient(store, item, DECISION, now, pinned)
    result, response = payload
    answer = result.value if kind == 'answer' else None
    with store.db() as db:
        db.execute('INSERT OR REPLACE INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?)',
                   (item['receipt'], 'answered' if answer else 'invalid', reason, answer and answer['choice'],
                    answer and answer['confidence'], answer and json.dumps(answer['probabilities']),
                    hashlib.sha256(call.body).hexdigest(), json.dumps(actual),
                    json.dumps(response.data, ensure_ascii=False), now))
    grade_item(store, item['receipt'], now, pinned)
    return 'answered' if answer else 'invalid'


def engine_input(store, receipt):
    item = store.rows('SELECT * FROM items WHERE receipt=?', (receipt,))[0]
    summary = store.rows('SELECT * FROM summaries WHERE receipt=?', (receipt,))
    decision = store.rows('SELECT * FROM decisions WHERE receipt=?', (receipt,))
    summary = summary[0] if summary else None
    decision = decision[0] if decision else None
    if decision and decision['state'] == 'answered':
        answer = {'state': 'answered', 'choice': decision['choice'], 'confidence': decision['confidence'],
                  'probabilities': json.loads(decision['probabilities'])}
    else:
        answer = {'state': 'invalid' if decision else 'missing'}
    return ge.EngineInput(
        receipt_no=receipt, company=item['company'] or '', title=item['title'],
        types=tuple(json.loads(item['types'] or '["other"]')), is_correction=bool(item['is_correction']),
        summary_state=summary['state'] if summary and summary['state'] in ge.SUMMARY_STATES else 'missing',
        number_flags=json.loads(summary['flags']) if summary and summary['flags'] else {}, decision=answer,
        meta={'prompt_version': PROMPT_VERSION_V4, 'criteria_sha256': CRITERIA_V4_SHA256, 'rules_sha256': RULES_SHA256,
              'summary_sha256': summary and summary['output_sha256'],
              'request_sha256': decision and decision['request_sha256'],
              'decided_at_utc': decision and decision['decided_at'] and utc_text(decision['decided_at'])})


def grade_item(store, receipt, now, pinned):
    engine = engine_input(store, receipt)
    result = ge.evaluate(engine, pinned['policy'])
    detail = None if engine.decision['state'] == 'answered' else 'decision_invalid'
    _store_grade(store, engine, result, detail, now)
    return result


def carry_over(store, now, pinned):
    """Items still waiting for AI 24 hours after collection end as review (budget_exhausted)."""
    late = store.rows("SELECT receipt FROM items WHERE state IN ('summary','decision') AND collected_at<=?",
                      (now - CARRY_SECONDS,))
    for row in late:
        grade_review(store, row['receipt'], 'budget_exhausted', now, pinned)
    return len(late)


# --- one run ---

def run_once(store, *, rules, pinned, clock=time.time, sleep=time.sleep, rss=None, live=False, reader=None,
             family_reader=None, list_reader=None, transport=None, max_items=15, run_caps=None, mode='replay',
             input_chars=DEFAULT_INPUT_CHARS, outbox=None, environ=None):
    """Collect, filter, read bodies, then summaries and decisions oldest first. Returns a result dict.

    In live mode with delivery switched on, retryable failures are sent back once and new final grades are
    offered to the dashboard outbox at the end of the run."""
    started = clock()
    result = {'mode': mode, 'started_kst': kst_text(started), 'input_chars': input_chars}
    with store.db() as db:
        run_id = db.execute('INSERT INTO runs (started, mode, key_source, project, pins) VALUES (?,?,?,?,?)',
                            (started, mode, None, PROJECT,
                             json.dumps(dict(pinned['record'], input_chars=input_chars,
                                             v1_root=str(rules.root))))).lastrowid
    with run_lock(store, started):
        result['recovered_reservations'] = recover_reservations(store, started)
        on, since = dl.active(store, environ) if mode == 'live' else (False, None)
        if on:
            result['retries'] = dl.schedule_retries(store, since, clock())
        if rss is not None:
            try:
                content = rss() if callable(rss) else rss
                result['collect'] = collect(store, content, clock(), live=live)
            except (vt.ReadError, ElementTree.ParseError, ValueError) as exc:
                result['collect'] = {'error': getattr(exc, 'reason', type(exc).__name__)}
        if list_reader is not None:
            result['recover'] = [recover_day(store, d, list_reader, clock()) for d in days_to_recover(store, clock())]
        result['filter'] = filter_new(store, rules, clock())
        result['carried_to_review'] = carry_over(store, clock(), pinned)
        bodies = {}
        if reader is not None:
            for item in store.rows("SELECT * FROM items WHERE state='body' ORDER BY collected_at, receipt LIMIT ?",
                                   (max_items,)):
                status = read_body(store, rules, reader, family_reader, item, clock(), pinned)
                bodies[status] = bodies.get(status, 0) + 1
        result['bodies'] = bodies
        steps = {}
        if transport is not None:
            env = {'clock': clock, 'sleep': sleep, 'run_caps': run_caps, 'input_chars': input_chars}
            try:
                for item in store.rows("""SELECT * FROM items WHERE state IN ('summary','decision')
                                          ORDER BY collected_at, receipt LIMIT ?""", (max_items,)):
                    if item['state'] == 'summary':
                        status = summarize_item(store, transport, item, env, pinned)
                        steps[f'summary:{status}'] = steps.get(f'summary:{status}', 0) + 1
                        if status != 'summarized':
                            continue
                        item = store.rows('SELECT * FROM items WHERE receipt=?', (item['receipt'],))[0]
                    status = decide_item(store, transport, item, env, pinned)
                    steps[f'decision:{status}'] = steps.get(f'decision:{status}', 0) + 1
            except Halt as halt:
                result['halt'] = str(halt)
        result['ai'] = steps
        if on:
            result['delivery'] = dl.deliver(store, outbox, since, clock())
        result['states'] = {r['state']: r['n'] for r in store.rows('SELECT state, COUNT(*) AS n FROM items GROUP BY state')}
    with store.db() as db:
        db.execute('UPDATE runs SET finished=?, result=? WHERE id=?', (clock(), json.dumps(result), run_id))
    return result


# --- network (live only) ---

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def redirect_path(location):
    """Where a redirect pointed: host and path only (no query or fragment), or None."""
    if not location:
        return None
    parts = urlsplit(location)
    return (parts.netloc + parts.path) or None


class Http:
    """Read-only GET/POST to the public DART site with an interval and a per-run request cap; every request logged."""

    def __init__(self, store, *, max_requests, interval=GET_INTERVAL, clock=time.time, sleep=time.sleep):
        self.store, self.max, self.interval, self.clock, self.sleep = store, max_requests, interval, clock, sleep
        self.count, self.last = 0, None
        self.opener = build_opener(NoRedirect)

    def _open(self, url, data, purpose):
        if not url.startswith('https://dart.fss.or.kr/'):
            raise vt.ReadError('foreign_host')
        if self.count >= self.max:
            raise vt.ReadError('request_cap')
        if self.last is not None and self.clock() - self.last < self.interval:
            self.sleep(self.interval - (self.clock() - self.last))
        self.count += 1
        self.last = self.clock()
        request = Request(url, data=None if data is None else urlencode(data).encode('utf-8'),
                          headers={'User-Agent': USER_AGENT})
        status, raw, charset, location = None, b'', None, None
        try:
            with self.opener.open(request, timeout=30) as reply:
                status, raw, charset = reply.status, reply.read(), reply.headers.get_content_charset()
        except HTTPError as exc:
            status = exc.code
            if 300 <= status < 400:
                location = redirect_path(exc.headers.get('Location') if exc.headers else None)
        except (URLError, OSError, HTTPException):
            status = None
        with self.store.db() as db:
            db.execute('INSERT INTO gets (at, method, url, status, bytes, purpose, location) VALUES (?,?,?,?,?,?,?)',
                       (self.last, 'POST' if data else 'GET', url, status, len(raw), purpose, location))
        if status is None:
            raise vt.ReadError('network_error')
        return status, raw, charset

    def get(self, url, purpose='page'):
        return self._open(url, None, purpose)

    def post(self, url, form, purpose='list'):
        return self._open(url, form, purpose)


def live_readers(http, input_chars=DEFAULT_INPUT_CHARS):
    """Live readers; a body stops after the front part it needs and may use at most DOC_GETS requests."""
    return {'rss': lambda: _rss(http),
            'reader': lambda r: vt.read_document(r, http.get, stop_after=input_chars, max_gets=DOC_GETS),
            'family_reader': lambda r: vt.read_family(r, http.get),
            'list_reader': lambda day: vt.read_daily_list(day, lambda u: http.get(u, 'list'), http.post)}


def _rss(http):
    status, raw, _ = http.get(RSS_URL, 'rss')
    if status != 200:
        raise vt.ReadError(f'http_{status}')
    return raw


def fixed_reader(bodies):
    """Offline body reader for replay: {receipt: text}; a missing receipt reads as unavailable."""
    def read(receipt):
        if receipt not in bodies:
            raise vt.ReadError('not_in_fixture')
        return {'input': bodies[receipt], 'sources': [{'url': vt.main_url(receipt), 'html_sha256': None, 'part': 0}],
                'used_parts': [0], 'omitted': [], 'scope': 'fixture', 'family': {'error': 'family_missing',
                'line': None, 'versions': []}, 'family_evidence': {'url': vt.main_url(receipt), 'html_sha256': None}}
    return read


# --- status and stop ---

def status(store, now=None):
    now = time.time() if now is None else now
    day, _ = pacific_day(now)
    calls = store.rows('SELECT model, COUNT(*) AS n FROM calls WHERE pacific_day=? GROUP BY model', (day,))
    return {'db': store.path.name, 'pacific_day': day,
            'items': {r['state']: r['n'] for r in store.rows('SELECT state, COUNT(*) AS n FROM items GROUP BY state')},
            'calls_today': {r['model']: r['n'] for r in calls}, 'daily_cap': DAILY_CAP,
            'stop': store.get('stop'), 'pause_until_kst': kst_text(store.get('pause_until')),
            'open_gaps': store.rows('SELECT COUNT(*) AS n FROM gaps WHERE recovered_at IS NULL')[0]['n'],
            'last_24h': last_day(store, now), 'delivery': dl.summary(store),
            'last_run': (store.rows('SELECT started, finished, mode, result FROM runs ORDER BY id DESC LIMIT 1') or [None])[0]}


def last_day(store, now):
    """First-day checks over the last 24 hours: requests and failures, RSS items without a receipt, provider
    pauses and call outcomes, runs that ended with a halt."""
    since = now - 24 * 3600
    gets = store.rows('SELECT purpose, status FROM gets WHERE at>=?', (since,))
    runs = [json.loads(r['result']) for r in store.rows('SELECT result FROM runs WHERE started>=? AND result IS NOT NULL',
                                                        (since,))]
    calls = store.rows('SELECT model, state, reason, http_status FROM calls WHERE started>=?', (since,))
    return {'runs': len(runs), 'halts': dict(Counter(r['halt'] for r in runs if r.get('halt'))),
            'rss_items_read': sum((r.get('collect') or {}).get('read', 0) for r in runs),
            'skipped_no_receipt': sum((r.get('collect') or {}).get('skipped_no_receipt', 0) for r in runs),
            'collect_errors': dict(Counter((r.get('collect') or {}).get('error') for r in runs
                                           if (r.get('collect') or {}).get('error'))),
            'gets': len(gets), 'gets_failed': sum(g['status'] != 200 for g in gets),
            'gets_by_purpose': dict(Counter(g['purpose'] for g in gets)),
            'calls': dict(Counter(f"{c['model']}:{c['state']}:{c['reason']}" for c in calls)),
            'http_429': sum(c['http_status'] == 429 for c in calls)}


def set_stop(store, reason, now, clear=False):
    if clear:
        with store.db() as db:
            db.execute("DELETE FROM meta WHERE key IN ('stop','pause_until','pause_reason')")
        return None
    store.put('stop', {'reason': reason, 'at': now, 'by': 'operator'})
    return store.get('stop')


# --- smoke on fixed inputs (DART-011B connection check, at most 5 + 5 calls) ---

SMOKE_MAX = 5


def smoke_items(store, count, now, rules):
    """Insert the first `count` non-correction DART-010 fixed inputs as ready-to-summarize items."""
    raw = (FIXTURES / 'dart010_inputs.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != '2b5742aecc2c4357e139e6582c52de8252f44bbf46851717a52ac15ef644a437':
        raise ValueError('DART-010 inputs differ from the frozen file')
    picked = [c for c in json.loads(raw)['cases'] if not c['correction'] and len(c['input']) < 20_000][:count]
    with store.db() as db:
        for c in picked:
            if digest(c['input']) != c['input_sha256']:
                raise ValueError('fixed input hash mismatch')
            title = f"{c['company']} - {c['title']}"
            add_item(db, c['receipt'], source='fixture', title=title, creator=c['company'], link=c['viewer'],
                     pub=c['date'], now=now)
            db.execute('''UPDATE items SET state='summary', company=?, types=?, is_correction=0, groups='[]', market=0
                WHERE receipt=? AND state='new' ''', (c['company'], json.dumps(classify_type(title)), c['receipt']))
            db.execute('''INSERT OR IGNORE INTO bodies (receipt, input, input_sha256, chars, sources, omitted,
                scope, read_at, complete) VALUES (?,?,?,?,?,?,?,?,1)''',
                       (c['receipt'], c['input'], c['input_sha256'], len(c['input']), json.dumps(c['sources']), '[]',
                        c.get('scope'), now))
    return [c['receipt'] for c in picked]


# --- CLI ---

def _transport_for(key):
    return lambda url, body: _post(url, body, key)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m dart_v2.parallel', description='DART-011 parallel runner')
    parser.add_argument('--db', default=os.environ.get('DART_V2_PARALLEL_DB'))
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run-once', help='collect, read and grade (default: replay of --rss, no network)')
    run.add_argument('--rss', help='fixed RSS file to replay (default mode)')
    run.add_argument('--bodies', help='with --rss: JSON {receipt: body text} for offline replay')
    run.add_argument('--live', action='store_true', help='read todayRSS, bodies and the daily list from DART')
    run.add_argument('--dry-run', action='store_true', help='no AI calls and no network')
    run.add_argument('--key-source', choices=KEY_SOURCES)
    run.add_argument('--key-file')
    run.add_argument('--max-items', type=int, default=15)
    run.add_argument('--max-gets', type=int, default=60)
    run.add_argument('--input-chars', type=int, help=f'front part limit (default {DEFAULT_INPUT_CHARS:,} or '
                                                    f'{INPUT_CHARS_ENV})')
    report = commands.add_parser('report', help='comparison report against a v1 database copy (read only)')
    report.add_argument('--v1-copy', required=True)
    report.add_argument('--out', required=True)
    report.add_argument('--seed', type=int, default=20261208)
    commands.add_parser('status')
    deliver = commands.add_parser('delivery', help='dashboard delivery switch (DART-012B); no option shows it')
    switch = deliver.add_mutually_exclusive_group()
    switch.add_argument('--on', action='store_true', help='offer grades made from now on to the outbox')
    switch.add_argument('--off', action='store_true', help='grades only (parallel behaviour)')
    stop = commands.add_parser('stop')
    stop.add_argument('--reason', default='operator')
    stop.add_argument('--clear', action='store_true')
    export = commands.add_parser('export', help='public contract JSONL (local files only, nothing is sent)')
    export.add_argument('--out', required=True)
    smoke = commands.add_parser('smoke', help='connection check on fixed inputs (at most 5 + 5 calls)')
    smoke.add_argument('--cases', type=int, default=SMOKE_MAX)
    smoke.add_argument('--key-source', choices=KEY_SOURCES, required=True)
    smoke.add_argument('--key-file')
    smoke.add_argument('--input-chars', type=int)
    parser.add_argument('--v1-root', help=f'checkout whose v1 list files are read (default {V1_ROOT_ENV} or this one)')
    args = parser.parse_args(argv)
    key = None
    try:
        default = default_dir() / ('smoke-011b.sqlite3' if args.command == 'smoke' else 'parallel.sqlite3')
        store = Store(Path(args.db) if args.db else default)
        if args.command == 'status':
            print(json.dumps(status(store), ensure_ascii=False, indent=1, default=str))
            return 0
        if args.command == 'delivery':
            if args.on or args.off:
                dl.switch(store, args.on, time.time())
            print(json.dumps(dl.summary(store), ensure_ascii=False, indent=1))
            return 0
        if args.command == 'stop':
            print(json.dumps({'stop': set_stop(store, args.reason, time.time(), args.clear)}, ensure_ascii=False))
            return 0
        if args.command == 'report':
            from .parallel_report import build_report
            out = build_report(store, Path(args.v1_copy), Path(args.out), seed=args.seed)
            print(json.dumps(out['files'], ensure_ascii=False, indent=1))
            return 0
        if args.command == 'export':
            from .parallel_report import export_contract
            print(json.dumps(export_contract(store, Path(args.out), time.time()), ensure_ascii=False, indent=1))
            return 0
        pinned = pins()
        rules = V1Rules(v1_root(args.v1_root))
        chars = input_limit(args.input_chars)
        if args.command == 'smoke':
            if not 1 <= args.cases <= SMOKE_MAX:
                raise ValueError('smoke is limited to 5 cases')
            key = load_key(args.key_source, key_file=args.key_file)
            smoke_items(store, args.cases, time.time(), rules)
            caps = {FLASH: args.cases, DECISION: args.cases}
            out = run_once(store, rules=rules, pinned=pinned, transport=_transport_for(key), max_items=args.cases,
                           run_caps=caps, mode='smoke', input_chars=chars)
        else:
            if args.dry_run and args.live:
                raise ValueError('--dry-run excludes --live')
            readers = {}
            if args.live:
                readers = live_readers(Http(store, max_requests=args.max_gets), chars)
            elif args.rss:
                readers = {'rss': Path(args.rss).read_bytes()}
                if args.bodies:
                    readers['reader'] = fixed_reader(json.loads(Path(args.bodies).read_text(encoding='utf-8')))
            transport = None
            if not args.dry_run:
                if not args.key_source:
                    raise ValueError('--key-source is required unless --dry-run')
                key = load_key(args.key_source, key_file=args.key_file)
                transport = _transport_for(key)
            out = run_once(store, rules=rules, pinned=pinned, rss=readers.get('rss'), live=args.live,
                           reader=readers.get('reader'), family_reader=readers.get('family_reader'),
                           list_reader=readers.get('list_reader'), transport=transport, max_items=args.max_items,
                           mode='live' if args.live else 'dry-run' if args.dry_run else 'replay', input_chars=chars,
                           outbox=os.environ.get(dl.OUTBOX_ENV))
        text = json.dumps(out, ensure_ascii=False, indent=1)
        print(text.replace(key, '[REDACTED]') if key else text)
        return 0 if 'halt' not in out or out['halt'] in ('run_cap', 'daily_cap', 'paused') else 3
    except FileNotFoundError:
        parser.exit(2, 'error: key_or_file_missing\n')
    except (ValueError, OSError, KeyError, sqlite3.Error, RuntimeError) as exc:
        parser.exit(2, f'error: {type(exc).__name__}\n')


if __name__ == '__main__':
    sys.exit(main())
