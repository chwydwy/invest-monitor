import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from contextlib import closing

from .replay import checked_db


OPERATING = '영업(잠정)실적(공정공시)'
CONSOLIDATED = '연결재무제표기준' + OPERATING
TYPES = {OPERATING, CONSOLIDATED}
CORRECTION = re.compile(r'^\[\s*(기재\s*정정|첨부\s*정정)\s*\]|^\(\s*(기재\s*정정|첨부\s*정정)\s*\)')
MARKET = re.compile(r'^\(\s*(?:코스피|코스닥|코넥스|유가증권시장|코스닥시장)\s*\)')
SUBSIDIARY = re.compile(r'(?:자회사|종속회사)의?주요경영사항|\[(?:자회사|종속회사)\]|\((?:자회사|종속회사)\)')
SEPARATOR = re.compile(r'\s+[-–—]\s+')
CODES = re.compile(r'(DART\s*기업코드|종목코드)\s*[:=]\s*([0-9a-zA-Z]+)\b', re.I)
DECISIONS = '''
CREATE TABLE IF NOT EXISTS earnings_routing (
    item_key TEXT PRIMARY KEY REFERENCES rss_items(item_key),
    state TEXT NOT NULL CHECK (state IN ('general', 'held', 'queued')),
    reason TEXT NOT NULL
)
'''
QUEUE = '''
CREATE TABLE IF NOT EXISTS preliminary_earnings (
    receipt_no TEXT PRIMARY KEY NOT NULL,
    item_key TEXT UNIQUE NOT NULL REFERENCES rss_items(item_key),
    company_id TEXT NOT NULL,
    company_name TEXT NOT NULL,
    stock_code TEXT,
    dart_corp_code TEXT,
    disclosure_type TEXT NOT NULL,
    statement_basis TEXT,
    correction_kind TEXT,
    original_receipt_no TEXT,
    state TEXT NOT NULL DEFAULT 'pending'
)
'''


def compact(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', value or ''))


class Targets:
    """An injected catalog of confirmed BL+JM identities."""

    def __init__(self, companies):
        self.companies = {}
        self.matches = defaultdict(set)
        for row in companies:
            identity, name = row['company_id'], row['name']
            aliases = row.get('aliases', [])
            if (not isinstance(identity, str) or not identity.strip() or identity in self.companies or
                    not isinstance(name, str) or not name.strip() or not isinstance(aliases, list) or
                    any(not isinstance(alias, str) or not alias.strip() for alias in aliases)):
                raise ValueError('Invalid or duplicate company identity in --targets')
            for field, pattern in [('stock_code', r'[0-9A-Z]{6}'), ('dart_corp_code', r'[0-9]{8}')]:
                code = row.get(field)
                if code is not None:
                    if not isinstance(code, str) or not re.fullmatch(pattern, code):
                        raise ValueError(f'Invalid {field} in --targets')
                    self.matches[field, code].add(identity)
            self.companies[identity] = row
            for label in (name, *aliases):
                self.matches['name', compact(label).casefold()].add(identity)

    def resolve(self, label):
        label = unicodedata.normalize('NFKC', label or '').strip()
        matches = []
        for code in CODES.finditer(label):
            field = 'stock_code' if code[1] == '종목코드' else 'dart_corp_code'
            matches.append(self.matches.get((field, code[2].upper()), set()))
        name = CODES.sub('', label).strip()
        name = re.sub(r'\(\s*\)|\[\s*\]', '', name)
        if name:
            matches.append(self.matches.get(('name', compact(name).casefold()), set()))
        # Every supplied name and code must independently identify the same company.
        if matches and all(len(match) == 1 and match == matches[0] for match in matches):
            return self.companies[next(iter(matches[0]))]
        return None


def load_targets(path):
    companies = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(companies, list) or not companies or
            any(not isinstance(row, dict) or not {'company_id', 'name'} <= row.keys() for row in companies)):
        raise ValueError('--targets must contain a nonempty list of company records')
    return Targets(companies)


def remove_prefixes(text, corrections):
    text = text.strip()
    while True:
        match = CORRECTION.match(text)
        if match:
            corrections.add(compact(match[1] or match[2]))
        else:
            match = MARKET.match(text)
        if not match:
            return text
        text = text[match.end():].strip()


def classify(item, targets):
    raw = unicodedata.normalize('NFKC', item['title_original'] or '').strip()
    corrections = set()
    title = remove_prefixes(raw, corrections)
    parts = SEPARATOR.split(title, maxsplit=1)
    reporter, report = parts if len(parts) == 2 else ('', title)
    company = targets.resolve(reporter)
    report = compact(remove_prefixes(report, corrections))
    has_subsidiary = bool(SUBSIDIARY.search(compact(raw)))
    # Recognize known wrapped forms for review while preserving the exclusion flag.
    kind = re.sub(r'^(?:\[(?:자회사|종속회사)\]|\((?:자회사|종속회사)\))|'
                  r'\((?:자회사|종속회사)의?주요경영사항\)$', '', report)
    if kind not in TYPES:
        return 'general', 'other_disclosure_type', None
    if has_subsidiary:
        return 'held', 'subsidiary_notice', None
    if len(corrections) > 1:
        return 'held', 'ambiguous_correction', None
    if company is None:
        return 'held', 'target_unconfirmed', None
    submitter = targets.resolve(item['creator_original'])
    if not submitter or company['company_id'] != submitter['company_id']:
        return 'held', 'direct_submission_unconfirmed', None
    if not item['receipt_no']:
        return 'held', 'receipt_unconfirmed', None
    values = (item['receipt_no'], item['item_key'], company['company_id'], company['name'],
              company.get('stock_code'), company.get('dart_corp_code'), kind,
              'consolidated' if kind == CONSOLIDATED else None, next(iter(corrections), None))
    return 'queued', 'direct_preliminary_earnings', values


def process_earnings(db_path, targets):
    path, exists = checked_db(db_path)
    if not exists:
        raise ValueError('Replay RSS before processing earnings')
    counts = dict(queued=0, held=0, general=0)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        db.execute('BEGIN IMMEDIATE')
        db.execute(DECISIONS)
        db.execute(QUEUE)
        items = db.execute('''
            SELECT i.* FROM rss_items i
            LEFT JOIN earnings_routing r ON r.item_key = i.item_key
            WHERE r.item_key IS NULL ORDER BY i.rowid
        ''').fetchall()
        for item in items:
            state, reason, values = classify(item, targets)
            if values is not None:
                db.execute('''
                    INSERT INTO preliminary_earnings
                    (receipt_no,item_key,company_id,company_name,stock_code,dart_corp_code,
                     disclosure_type,statement_basis,correction_kind) VALUES (?,?,?,?,?,?,?,?,?)
                ''', values)
            db.execute('INSERT INTO earnings_routing VALUES (?,?,?)', (item['item_key'], state, reason))
            counts[state] += 1
    return counts


def inspect_earnings(db_path):
    path, exists = checked_db(db_path)
    if not exists:
        raise ValueError(f'Test database does not exist: {path}')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        capture = 'LEFT JOIN rss_capture c USING (item_key)' if 'rss_capture' in tables else ''
        collected = 'c.collected_at' if capture else 'NULL AS collected_at'
        if 'earnings_routing' in tables:
            routing = 'LEFT JOIN earnings_routing r USING (item_key)'
            status = "COALESCE(r.state, 'pending') AS state, r.reason"
            queue = [dict(row) for row in db.execute(f'''
                SELECT e.*,i.title_original,i.creator_original,i.link_original,i.published_at_original,
                       {collected}
                FROM preliminary_earnings e JOIN rss_items i USING (item_key) {capture}
                ORDER BY e.rowid
            ''')]
        else:
            routing, status, queue = '', "'pending' AS state, NULL AS reason", []
        inputs = [dict(row) for row in db.execute(f'''
            SELECT i.*, {status}, {collected}
            FROM rss_items i {routing} {capture} ORDER BY i.rowid
        ''')]
        conflicts = db.execute('SELECT COUNT(*) FROM rss_conflicts').fetchone()[0] if 'rss_conflicts' in tables else 0
    return dict(inputs=inputs, queue=queue, conflicts=conflicts)
