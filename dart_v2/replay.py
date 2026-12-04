import hashlib
import json
import re
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import gettempdir
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree


TEST_DIRECTORY = 'invest-monitor-dart-v2'
APPLICATION_ID = 0x44525432  # DRT2
RSS_CREATOR = '{http://purl.org/dc/elements/1.1/}creator'
RESERVED_DB_NAMES = {'analysis.sqlite3', 'dashboard_outbox.sqlite3'}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS rss_items (
    item_key TEXT PRIMARY KEY NOT NULL,
    receipt_no TEXT UNIQUE,
    title_original TEXT,
    creator_original TEXT,
    link_original TEXT,
    published_at_original TEXT
)
'''
CAPTURE_SCHEMA = '''
CREATE TABLE IF NOT EXISTS rss_capture (
    item_key TEXT PRIMARY KEY REFERENCES rss_items(item_key),
    collected_at TEXT NOT NULL
)
'''
CONFLICT_SCHEMA = '''
CREATE TABLE IF NOT EXISTS rss_conflicts (
    item_key TEXT NOT NULL REFERENCES rss_items(item_key),
    variant TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    PRIMARY KEY (item_key, variant)
)
'''


def test_directory():
    return Path(gettempdir()).resolve() / TEST_DIRECTORY


def default_db():
    return test_directory() / 'replay.sqlite3'


def checked_node(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    reparse = getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if reparse or not valid:
        raise ValueError(f'Unsafe test path (link, reparse point or unexpected file type): {path}')
    return True


def checked_db(path):
    root = test_directory()
    if path.name.casefold() in RESERVED_DB_NAMES:
        raise ValueError(f'Operating database name is forbidden: {path.name}')
    if not re.fullmatch(r'[a-zA-Z0-9_-]+\.sqlite3', path.name):
        raise ValueError('Test DB filename must contain only letters, digits, _ or - before .sqlite3')
    checked_node(root, directory=True)
    resolved = path.resolve()
    if resolved.parent != root or path.parent.resolve() != root:
        raise ValueError(f'Test DB must be directly inside {root}')
    # Check the directory entry as well as its resolved target. SQLite can
    # open or create sidecars alongside the validated database path.
    candidate = root / path.name
    exists = checked_node(candidate)
    for suffix in ('-journal', '-wal', '-shm'):
        checked_node(candidate.with_name(candidate.name + suffix))
    if exists:
        with candidate.open('rb') as file:
            header = file.read(72)
        if (not header.startswith(b'SQLite format 3\0') or len(header) < 72 or
                int.from_bytes(header[68:72], 'big') != APPLICATION_ID):
            raise ValueError(f'Existing file is not a DART v2 test database: {candidate}')
    return candidate, exists


def receipt_number(link):
    try:
        url = urlsplit(link or '')
    except ValueError:
        return None
    if (url.scheme not in ('http', 'https') or url.netloc.lower() != 'dart.fss.or.kr' or
            url.path != '/dsaf001/main.do'):
        return None
    values = parse_qs(url.query, keep_blank_values=True).get('rcpNo', [])
    if len(values) == 1 and re.fullmatch(r'[0-9]{14}', values[0]):
        return values[0]
    return None


def read_rss(path):
    root = ElementTree.parse(path).getroot()
    channels = root.findall('channel')
    if root.tag != 'rss' or len(channels) != 1:
        raise ValueError('Invalid RSS structure: expected rss with one channel')
    rows = []
    for item in channels[0].findall('item'):
        fields = tuple(item.findtext(tag) for tag in ('title', RSS_CREATOR, 'link', 'pubDate'))
        receipt = receipt_number(fields[2])
        if receipt:
            key = f'dart:{receipt}'
        else:
            encoded = json.dumps(fields, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            key = 'rss:' + hashlib.sha256(encoded).hexdigest()
        rows.append((key, receipt, *fields))
    return rows


def replay(rss_path, db_path):
    path, _ = checked_db(db_path)
    rows = read_rss(rss_path)
    path.parent.mkdir(exist_ok=True)
    inserted = duplicates = conflicts = 0
    collected_at = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('PRAGMA foreign_keys = ON')
        db.execute('BEGIN IMMEDIATE')
        db.execute(f'PRAGMA application_id = {APPLICATION_ID}')
        for schema in (SCHEMA, CAPTURE_SCHEMA, CONFLICT_SCHEMA):
            db.execute(schema)
        for row in rows:
            prior = db.execute('SELECT * FROM rss_items WHERE item_key = ?', (row[0],)).fetchone()
            if prior is None:
                db.execute('INSERT INTO rss_items VALUES (?, ?, ?, ?, ?, ?)', row)
                db.execute('INSERT INTO rss_capture VALUES (?, ?)', (row[0], collected_at))
                inserted += 1
            elif prior == row:
                duplicates += 1
            else:
                variant = json.dumps(row[1:], ensure_ascii=False, separators=(',', ':'))
                db.execute('INSERT INTO rss_conflicts VALUES (?, ?, ?) ON CONFLICT DO NOTHING',
                           (row[0], variant, collected_at))
                conflicts += 1
        total = db.execute('SELECT COUNT(*) FROM rss_items').fetchone()[0]
    return dict(db=str(path), read=len(rows), inserted=inserted, duplicates=duplicates,
                conflicts=conflicts, total=total)


def inspect_db(db_path):
    path, exists = checked_db(db_path)
    if not exists:
        raise ValueError(f'Test database does not exist: {path}')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        items = [dict(row) for row in db.execute('SELECT * FROM rss_items ORDER BY rowid')]
    return dict(db=str(path), total=len(items), items=items)
