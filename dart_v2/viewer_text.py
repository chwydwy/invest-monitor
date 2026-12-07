"""DART-011B: public DART viewer pages and the daily list as text (pure functions; fetching is injected).

The conversion follows the DART-007B0 / DART-010-0 input rules (scratch tools then, a module now):
- tables: each row of the outermost table becomes one 'a | b | c' line; nested tables are flattened;
- a multi-part report drops the cover and the signer part, then each part starts with '[part title]';
- contact lines are dropped, a personal birth date value becomes '[제외]', and in a multi-part report a
  line over 1,000 characters is dropped; every dropped or changed line is listed in `omitted`.
HTML is never stored; only its SHA-256 is kept as evidence.
"""
import hashlib
import html
import re
from html.parser import HTMLParser
from urllib.parse import urlencode

BASE = 'https://dart.fss.or.kr'
LONG_LINE = 1000
COVER = '주요사항보고서 / 거래소 신고의무 사항'
BIRTH = re.compile(r'(생년월일\s*\|\s*)\d{6,8}')
CONTACT = re.compile(r'담당자|작 성 책 임 자|\(전 화\)|\btel\b|\(fax\)', re.I)
NODE_SPLIT = re.compile(r'var node\d+ = \{\};')
NODE_FIELD = re.compile(r"node\d+\['(\w+)'\]\s*=\s*\"([^\"]*)\"")
VIEW_DOC = r'viewDoc\("{rcp}", "(\d+)", "(\d+)", "(\d+)", "(\d+)", "([^"]+)"'
BLOCKED = re.compile(r'captcha|자동입력 ?방지|보안문자', re.I)
RECEIPT = re.compile(r'^\d{14}$')
LIST_COUNT = re.compile(r'\[\s*(\d+)\s*/\s*(\d+)\s*\]')
LIST_TOTAL = re.compile(r'id="totalCnt"\s+value="(\d+)"')
ROW = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
CELL = re.compile(r'<td[^>]*>(.*?)</td>', re.S)


class Text(HTMLParser):
    """Rows of the outermost table become 'a | b | c' lines; nested tables are flattened into the cell."""

    def __init__(self):
        super().__init__()
        self.out, self.skip, self.depth, self.cells = [], 0, 0, None

    def _sink(self, s):
        if self.cells is not None and self.cells:
            self.cells[-1].append(s)
        elif self.cells is None:
            self.out.append(s)

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.skip += 1
            return
        if tag == 'table':
            self.depth += 1
        if self.depth > 1:
            if tag in ('td', 'th', 'tr', 'br', 'p', 'div'):
                self._sink(' ')
            return
        if tag == 'tr':
            self.cells = []
        elif tag in ('td', 'th') and self.cells is not None:
            self.cells.append([])
        elif tag in ('br', 'p', 'div'):
            self._sink('\n' if self.cells is None else ' ')

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.skip -= 1
            return
        if tag == 'table':
            self.depth -= 1
            return
        if self.depth > 1:
            return
        if tag == 'tr' and self.cells is not None:
            row = [re.sub(r'\s+', ' ', ''.join(c)).strip() for c in self.cells]
            self.out.append('\n' + ' | '.join(row) + '\n')
            self.cells = None
        elif tag in ('p', 'div') and self.cells is None:
            self.out.append('\n')

    def handle_data(self, data):
        if not self.skip:
            self._sink(data)

    def lines(self):
        text = ''.join(self.out).replace('\xa0', ' ')
        return [re.sub(r'[ \t]+', ' ', line).strip() for line in text.split('\n') if line.strip()]


def text_lines(page):
    parser = Text()
    parser.feed(page)
    parser.close()
    return parser.lines()


def blocked(page):
    return bool(BLOCKED.search(page))


def main_url(receipt):
    if not RECEIPT.match(receipt or ''):
        raise ValueError('receipt number must be 14 digits')
    return f'{BASE}/dsaf001/main.do?rcpNo={receipt}'


def document_parts(page, receipt):
    """[(part title, viewer URL)] from a dsaf001/main.do page: the table-of-contents nodes, else the one viewDoc."""
    nodes = []
    for block in NODE_SPLIT.split(page)[1:]:
        fields = dict(NODE_FIELD.findall(block))
        if fields.get('rcpNo') == receipt and all(k in fields for k in ('dcmNo', 'eleId', 'offset', 'length', 'dtd')):
            nodes.append(fields)
    if nodes:
        return [(n.get('text', ''), viewer_url(receipt, n['dcmNo'], n['eleId'], n['offset'], n['length'], n['dtd']))
                for n in nodes]
    m = re.search(VIEW_DOC.format(rcp=receipt), page)
    return [('본문', viewer_url(receipt, *m.groups()))] if m else []


def viewer_url(receipt, dcm, ele, offset, length, dtd):
    return (f'{BASE}/report/viewer.do?' +
            urlencode({'rcpNo': receipt, 'dcmNo': dcm, 'eleId': ele, 'offset': offset, 'length': length, 'dtd': dtd}))


def convert(parts, many=None):
    """parts: [{'part', 'toc', 'lines'}] -> (input text, used part numbers, omitted, scope).

    `many` is whether the document has more than one part; it defaults to the parts given, and is passed
    explicitly when only the first parts of a longer document were read (the rules depend on it)."""
    used, blocks, omitted, skipped = [], [], [], []
    many = len(parts) > 1 if many is None else many
    for p in parts:
        i, lines = p['part'], list(p['lines'])
        if many and lines and (lines[0] == COVER or any('작 성 책 임 자' in line for line in lines)):
            skipped.append(p['toc'])
            continue
        if lines and '/(' in lines[0]:
            lines = lines[1:]
        kept = []
        for n, line in enumerate(lines):
            if CONTACT.search(line):
                omitted.append({'part': i, 'line': n, 'chars': len(line), 'reason': 'contact'})
            elif many and len(line) > LONG_LINE:
                omitted.append({'part': i, 'line': n, 'chars': len(line), 'reason': 'long_clause'})
            else:
                redacted = BIRTH.sub(r'\1[제외]', line)
                if redacted != line:
                    omitted.append({'part': i, 'line': n, 'chars': len(line), 'reason': 'birthdate_redacted'})
                kept.append(redacted)
        if many and lines:
            kept = [f'[{lines[0]}]'] + (kept[1:] if kept and kept[0] == lines[0] else kept)
        used.append(i)
        blocks.append('\n'.join(kept))
    scope = ('서식 본문 전체(뷰어 머리줄 제외)' if not many else
             '보고서 본문 구역 전체' + (f' (제외 구역: {", ".join(skipped)})' if skipped else '') +
             f'. {LONG_LINE:,}자 초과 줄은 제외') + '. 담당자·전화 줄은 제외, 개인 생년월일 값은 [제외]'
    return '\n'.join(blocks).strip(), used, omitted, scope


def read_document(receipt, get, *, stop_after=None, max_gets=None):
    """Body text through an injected `get(url) -> (status, bytes, charset)`. Returns a dict or raises ReadError.

    Reads main.do once, then each part. The main page is also returned (as its version list only) so a
    correction can be linked without another GET.

    `stop_after` (DART-011H): once the text of the parts read so far is longer than this many characters, the
    remaining parts are not read (`complete` is then False). Later parts only append after earlier ones, so the
    first `stop_after` characters are the same as with the whole document, and so is the front part cut from it.
    `max_gets`: requests allowed for this document (main page included); more raises ReadError('body_too_large').
    """
    from .correction_link import parse_family
    page, evidence = _page(get, main_url(receipt))
    targets = document_parts(page, receipt)
    if not targets:
        raise ReadError('no_document_node')
    many, gets, complete = len(targets) > 1, 1, True
    parts, sources = [], []
    for i, (toc, url) in enumerate(targets):
        if max_gets is not None and gets >= max_gets:
            raise ReadError('body_too_large')
        body, ev = _page(get, url)
        gets += 1
        parts.append({'part': i, 'toc': toc, 'lines': text_lines(body)})
        sources.append(dict(ev, part=i, toc=toc))
        if stop_after is not None and i + 1 < len(targets) and len(convert(parts, many)[0]) > stop_after:
            complete = False
            break
    text, used, omitted, scope = convert(parts, many)
    if not text:
        raise ReadError('empty_body')
    if not complete:
        scope += f'. 앞 {stop_after:,}자를 넘은 뒤 남은 구역은 읽지 않음 ({len(parts)}/{len(targets)}개 구역)'
    return {'input': text, 'sources': sources, 'used_parts': used, 'omitted': omitted, 'scope': scope,
            'family': parse_family(page), 'family_evidence': evidence, 'complete': complete,
            'parts_total': len(targets), 'parts_read': len(parts)}


def read_family(receipt, get):
    from .correction_link import parse_family
    page, evidence = _page(get, main_url(receipt))
    return parse_family(page), evidence


class ReadError(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _page(get, url):
    status, raw, charset = get(url)
    if status != 200:
        raise ReadError(f'http_{status}')
    page = raw.decode(charset or 'utf-8', errors='replace')
    if blocked(page):
        raise ReadError('blocked_page')
    return page, {'url': url, 'html_sha256': hashlib.sha256(raw).hexdigest()}


# --- daily list (public 'today' list, 100 rows per page) ---

def list_requests(day):
    """Requests for one KST day 'YYYY-MM-DD': page 1 is mainAll.do, later pages are search.ax (POST form)."""
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
        raise ValueError('day must be YYYY-MM-DD')
    dotted = day.replace('-', '.')
    form = {'currentPage': '', 'maxResults': '', 'maxLinks': '', 'sort': '', 'series': '', 'pageGrouping': '',
            'mdayCnt': '0', 'selectDate': dotted, 'textCrpCik': ''}

    def page(n):
        if n == 1:
            return (f'{BASE}/dsac001/mainAll.do?selectDate={dotted}', None)
        return (f'{BASE}/dsac001/search.ax', dict(form, currentPage=str(n)))
    return page


def _cell_text(fragment):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', fragment))).strip()


def parse_daily_list(page):
    """(current page, pages, total, rows) from a daily list page. Rows keep the list fields as shown."""
    count = LIST_COUNT.search(page)
    total = LIST_TOTAL.search(page)
    rows = []
    for tr in ROW.findall(page):
        receipt = re.search(r'rcpNo=(\d{14})', tr)
        cells = CELL.findall(tr)
        if not receipt or len(cells) < 5:
            continue
        market = re.search(r'<span[^>]*class="tag[^"]*"[^>]*>\s*([^<\s]+)\s*</span>', cells[1])
        company = _cell_text(re.sub(r'<span[^>]*class="tag[^"]*"[^>]*>.*?</span>', '', cells[1], flags=re.S))
        rows.append({'receipt': receipt[1], 'time': _cell_text(cells[0]), 'market': market[1] if market else None,
                     'company': company, 'title': _cell_text(cells[2]), 'filer': _cell_text(cells[3]),
                     'date': _cell_text(cells[4])})
    return (int(count[1]) if count else None, int(count[2]) if count else None,
            int(total[1]) if total else None, rows)


def read_daily_list(day, get, post, *, max_pages=20):
    """All rows of one day with an injected `get(url)` and `post(url, form)` (both -> (status, bytes, charset))."""
    page_of = list_requests(day)
    rows, pages, total, gets = [], None, None, 0
    n = 1
    while True:
        url, form = page_of(n)
        status, raw, charset = get(url) if form is None else post(url, form)
        gets += 1
        if status != 200:
            raise ReadError(f'http_{status}')
        text = raw.decode(charset or 'utf-8', errors='replace')
        if blocked(text):
            raise ReadError('blocked_page')
        current, pages_seen, total_seen, found = parse_daily_list(text)
        pages = pages_seen if pages is None else pages
        total = total_seen if total is None else total
        rows += found
        if pages is None or n >= pages or not found:
            break
        n += 1
        if n > max_pages:
            raise ReadError('too_many_pages')
    unique = {r['receipt']: r for r in rows}
    return {'day': day, 'total': total, 'pages': pages, 'requests': gets, 'rows': list(unique.values())}
