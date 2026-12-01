"""Slow durable universe scan, injected fetcher; no article/AI processing here."""
import json
from datetime import datetime
from pathlib import Path


def universe(root=None):
    root = Path(root or Path(__file__).parent)
    aliases = json.loads((root / 'DASHBOARD_COMPANY_ALIASES.json').read_text(encoding='utf-8'))
    canonical = {name: c['name'] for c in aliases['companies'] for name in [c['name'], *c['aliases']]}
    catalog = json.loads((root / 'DASHBOARD_COMPANIES.json').read_text(encoding='utf-8'))['companies']
    by_name = {c['name']: c for c in catalog}
    rows = {}
    for filename in ('companies_BAMK_BL.txt', 'companies_JM.txt'):
        for name in (root / 'dart_monitor' / filename).read_text(encoding='utf-8').splitlines():
            if not name.strip():
                continue
            name = canonical.get(name.strip(), name.strip())
            row = by_name[name]
            code = row.get('stock_code')
            if not code:
                raise ValueError('universe code missing')
            rows.setdefault(code, row)
    return list(rows.values())


class Scanner:
    def __init__(self, queue, companies, start_at, interval=45, pages=5, observe=None):
        self.q, self.companies = queue, companies
        self.start = datetime.fromisoformat(start_at)
        if self.start.tzinfo is None:
            raise ValueError('expansion start requires an explicit timezone')
        if not companies or pages<1:
            raise ValueError('companies and a positive page limit are required')
        self.interval, self.pages = max(20, interval), pages
        self.observe = observe

    def record_observation(self, **fields):
        if self.observe:
            try:
                self.observe(fields)
            except OSError:
                pass

    def step(self, fetch, active=True):
        if not active:
            return 'inactive'
        now = self.q.clock()
        if now < self.start.timestamp():
            return 'before_start'
        if now < self.q.get('scan_due', 0):
            return 'waiting'
        cursor = self.q.get('cursor', 0) % len(self.companies)
        company = self.companies[cursor]
        code = company['stock_code']
        with self.q.db() as db:
            prior = db.execute('SELECT * FROM scans WHERE company=?', (code,)).fetchone()
        boundary = datetime.fromisoformat(prior['checkpoint']) if prior and prior['checkpoint'] else self.start
        cutover = self.q.get('news_title_cutover')
        floor = max(self.start, datetime.fromisoformat(cutover)) if cutover else self.start
        newest = boundary
        complete, gap = False, 'page_cap'
        last_start = now
        progress = self.q.get('scan_progress', {})
        page = progress.get('page', 1) if progress.get('code') == code else 1
        if progress.get('code') == code:
            newest = datetime.fromisoformat(progress['newest'])
        try:
            for _ in range(1):
                last_start = self.q.clock()
                try:
                    batch, exhausted = fetch(code, page)
                except Exception as exc:
                    status = getattr(getattr(exc, 'response', None), 'status_code', None)
                    self.record_observation(event='news_list_request', code=code, page=page,
                        started=last_start, elapsed=self.q.clock()-last_start, interval=self.interval,
                        result=type(exc).__name__, http_status=status)
                    raise
                self.record_observation(event='news_list_request', code=code, page=page,
                    started=last_start, elapsed=self.q.clock()-last_start, interval=self.interval,
                    result='success', http_status=200)
                for item in batch:
                    date = datetime.fromisoformat(item['published_at'])
                    if date < max(boundary, floor):
                        complete = True
                        continue
                    newest = max(newest, date)
                    with self.q.db() as db:
                        self.q.insert_discovery(db,'news',item['id'],code,item,prefixed=False)
                self.q.record(success='news_collect')
                complete = complete or exhausted
                if complete:
                    gap = None
                    break
                if page < self.pages:
                    self.q.put('scan_progress', dict(code=code,page=page+1,newest=newest.isoformat()))
                    self.q.put('scan_due', last_start + self.interval)
                    return 'more_pages'
        except Exception as exc:
            gap = type(exc).__name__
            self.q.record_error('news_collect','news',gap)
        with self.q.db() as db:
            db.execute('INSERT OR REPLACE INTO scans VALUES (?,?,?,?)',
                       (code, self.q.clock() if gap is None else (prior['last_success'] if prior else None),
                        newest.isoformat() if gap is None else boundary.isoformat(), gap))
            if gap:
                db.execute('INSERT INTO gaps(company,at,boundary,reason) VALUES (?,?,?,?)',
                           (code,self.q.clock(),boundary.isoformat(),gap))
        self.q.put('scan_due', last_start + (max(300, self.interval * 2) if gap else self.interval))
        self.q.put('cursor', (cursor + 1) % len(self.companies))
        self.q.put('scan_progress', {})
        started = self.q.get('cycle_started', now)
        if cursor + 1 == len(self.companies):
            completed = self.q.clock()
            self.q.put('cycle_seconds', completed - started)
            self.record_observation(event='news_list_cycle', cycle_started=started, completed=completed,
                                    elapsed=completed-started, company_count=len(self.companies))
            started = completed
        self.q.put('cycle_started', started)
        return gap or 'success'
