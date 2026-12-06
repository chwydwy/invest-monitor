"""DART-009A: before/after differences of a correction disclosure, read from frozen text (pure Python).

Three layouts are read:
- 'exchange': the exchange form header `정정항목 | 정정전 | 정정후`, rows until a line of `-`;
  the reason is the `정정사유` line above the table.
- 'report': the 주요사항보고서 header `항 목 | 정정사유 | 정 정 전 | 정 정 후`; rows carry 4 cells (item,
  reason, before, after) or 3 cells (item, before, after). `※` lines are notes; the table ends at the
  first other line without a `|`.
- 'arrow': the condensed DART-005 inputs, `<item> | <before> → <after>` (a leading `정정 전/후 ` is
  dropped from the item); the reason is the `정정사유 | ...` line.
The 'arrow' layout is for the frozen fixtures only (DART-009A-REVIEW 3): the default `layouts` is
OPERATIONAL_LAYOUTS (exchange, report); pass FIXTURE_LAYOUTS to read the DART-005 excerpts.
Anything else is a parse failure: `changes` is None, never an empty (= no change) list.

Each value cell becomes a sequence of tokens: dates, numbers (Decimal, with the unit seen in the cell or
the item: 원, 주, %) and unknown placeholders (`-` as a whole cell, `(추후 확정)`), which are None and
not 0. Cells longer than TEXT_LIMIT are compared as text only. Rows whose token sequences cannot be
paired one to one are counted as unparsed. No network, no file writes.
"""
import re
from datetime import date
from decimal import Decimal, InvalidOperation

TEXT_LIMIT = 100
OPERATIONAL_LAYOUTS = ('exchange', 'report')
FIXTURE_LAYOUTS = ('exchange', 'report', 'arrow')
UNKNOWN = ('(추후 확정)', '(추후확정)', '미정')
_DATE = r'(\d{4})(?:-|년\s*)(\d{1,2})(?:-|월\s*)(\d{1,2})일?'
_NUMBER = r'(?<![\w.])\d[\d,]*(?:\.\d+)?'
_UNKNOWN = '|'.join(re.escape(u) for u in UNKNOWN)
_TOKEN = re.compile(rf'(?P<date>{_DATE})|(?P<unknown>{_UNKNOWN})|(?P<number>{_NUMBER})(?P<suffix>원|주|%)?')
_UNIT_LABEL = re.compile(r'\((원|주|%)\)')
_FOOTNOTE = re.compile(r'\(주\d+\)')
EXCHANGE_HEADER = re.compile(r'^정정항목\s*\|\s*정정\s*전\s*\|\s*정정\s*후$')
REPORT_HEADER = re.compile(r'^항\s*목\s*\|\s*정정사유\s*\|\s*정\s*정\s*전\s*\|\s*정\s*정\s*후$')


def _cells(line):
    return [c.strip() for c in line.split('|')]


def _units(text):
    return _UNIT_LABEL.findall(text)


def tokens(cell, item=''):
    """Value tokens of one cell: ('date', date|None) | ('number', Decimal, unit|None) | ('unknown',)."""
    cell = cell.strip()
    if cell in ('-', ''):
        return [('unknown',)]
    item_units = _units(item)
    out, last_label = [], None
    text = _FOOTNOTE.sub(' ', cell)
    pos = 0
    for m in _TOKEN.finditer(text):
        labels = _units(text[pos:m.start()])
        if labels:
            last_label = labels[-1]
        pos = m.end()
        if m['date']:
            y, mo, d = (int(g) for g in re.match(_DATE, m['date']).groups())
            try:
                out.append(('date', date(y, mo, d)))
            except ValueError:
                out.append(('date', None))
        elif m['unknown']:
            out.append(('unknown',))
        else:
            try:
                value = Decimal(m['number'].replace(',', ''))
            except InvalidOperation:
                value = None
            unit = m['suffix'] or last_label or (item_units[0] if len(item_units) == 1 else None)
            out.append(('number', value, unit))
    return out


def _skeleton(cell):
    """The cell with every value token removed, for text comparison (a whole-cell `-` is a value)."""
    if cell.strip() == '-':
        return ''
    return re.sub(r'\s+', ' ', _TOKEN.sub(' ', _FOOTNOTE.sub(' ', cell))).strip()


def compare_row(item, before, after):
    """One row: {'item', 'before', 'after', 'status', 'pairs', 'text_changed'}.

    status: 'unchanged' | 'changed' | 'unparsed' (token sequences cannot be paired).
    """
    row = {'item': item, 'before': before, 'after': after, 'pairs': [], 'text_changed': False}
    if re.sub(r'\s+', ' ', before) == re.sub(r'\s+', ' ', after):
        row['status'] = 'unchanged'
        return row
    if len(before) > TEXT_LIMIT or len(after) > TEXT_LIMIT:
        row.update(status='changed', text_changed=True, mode='text')
        return row
    tb, ta = tokens(before, item), tokens(after, item)
    if len(tb) != len(ta):
        row['status'] = 'unparsed'
        row['reason'] = f'token count {len(tb)} != {len(ta)}'
        return row
    for b, a in zip(tb, ta):
        kinds = {b[0], a[0]} - {'unknown'}
        if len(kinds) > 1:
            row['status'] = 'unparsed'
            row['reason'] = f'kind {b[0]} != {a[0]}'
            row['pairs'] = []
            return row
        kind = kinds.pop() if kinds else 'unknown'
        bv = b[1] if b[0] != 'unknown' else None
        av = a[1] if a[0] != 'unknown' else None
        pair = {'kind': kind, 'before': bv, 'after': av, 'changed': bv != av or b[0] != a[0]}
        if kind == 'number':
            units = {u for u in (b[2] if b[0] == 'number' else None, a[2] if a[0] == 'number' else None) if u}
            pair['unit'] = units.pop() if len(units) == 1 else None
            pair['relative_change'] = ((av - bv) / bv) if bv not in (None, 0) and av is not None else None
        elif kind == 'date':
            pair['day_difference'] = (av - bv).days if bv is not None and av is not None else None
        row['pairs'].append(pair)
    row['text_changed'] = _skeleton(before) != _skeleton(after)
    row['status'] = 'changed' if row['text_changed'] or any(p['changed'] for p in row['pairs']) else 'unchanged'
    return row


def _find_reason(lines):
    for line in lines:
        cells = _cells(line)
        if len(cells) >= 2 and re.sub(r'^\d+\.\s*', '', cells[0]) == '정정사유':
            return cells[1]
    return None


def parse(text, layouts=OPERATIONAL_LAYOUTS):
    """{'layout', 'reason', 'rows', 'notes', 'unparsed_lines'}; layout None when no table is found."""
    unknown = set(layouts) - set(FIXTURE_LAYOUTS)
    if unknown:
        raise ValueError(f'unknown layouts: {sorted(unknown)}')
    lines = [l.strip() for l in text.splitlines()]
    result = {'layout': None, 'reason': None, 'rows': None, 'notes': 0, 'unparsed_lines': []}
    for i, line in enumerate(lines):
        if 'exchange' in layouts and EXCHANGE_HEADER.match(line):
            result.update(layout='exchange', reason=_find_reason(lines[:i]), rows=[])
            for body in lines[i + 1:]:
                if body == '-' or not body:
                    break
                cells = _cells(body)
                if len(cells) == 3:
                    result['rows'].append(compare_row(*cells))
                else:
                    result['unparsed_lines'].append(body)
            return result
        if 'report' in layouts and REPORT_HEADER.match(line):
            result.update(layout='report', rows=[])
            reasons = []
            for body in lines[i + 1:]:
                if '|' not in body:
                    if body.startswith('※'):
                        result['notes'] += 1
                        continue
                    break
                cells = _cells(body)
                if len(cells) == 4:
                    reasons.append(cells[1])
                    result['rows'].append(compare_row(cells[0], cells[2], cells[3]))
                elif len(cells) == 3:
                    result['rows'].append(compare_row(*cells))
                else:
                    result['unparsed_lines'].append(body)
            result['reason'] = ' / '.join(dict.fromkeys(reasons)) or None
            return result
    arrows = [l for l in lines if '|' in l and '→' in l]
    if arrows and 'arrow' in layouts:
        result.update(layout='arrow', reason=_find_reason(lines), rows=[])
        for body in arrows:
            item, value = body.split('|', 1)
            parts = value.split('→')
            if len(parts) != 2:
                result['unparsed_lines'].append(body)
                continue
            item = re.sub(r'^정정\s*전/후\s*', '', item.strip())
            result['rows'].append(compare_row(item, parts[0].strip(), parts[1].strip()))
    return result


def summarize(text, layouts=OPERATIONAL_LAYOUTS):
    """Per-case figures. Counts are None when the text has no correction table (not 0)."""
    p = parse(text, layouts)
    if p['rows'] is None:
        return {'layout': None, 'reason': None, 'changed_rows': None, 'unchanged_rows': None,
                'unparsed_rows': None, 'number_changes': None, 'date_changes': None, 'text_changes': None,
                'unknown_values': None, 'max_abs_relative_change': None, 'max_abs_day_difference': None,
                'date_only': None, 'rows': None}
    changed = [r for r in p['rows'] if r['status'] == 'changed']
    pairs = [x for r in changed for x in r['pairs'] if x['changed']]
    numbers = [x for x in pairs if x['kind'] == 'number']
    dates = [x for x in pairs if x['kind'] == 'date']
    rel = [abs(x['relative_change']) for x in numbers if x['relative_change'] is not None]
    days = [abs(x['day_difference']) for x in dates if x['day_difference'] is not None]
    text_changes = sum(1 for r in changed if r['text_changed'])
    return {
        'layout': p['layout'], 'reason': p['reason'],
        'changed_rows': len(changed),
        'unchanged_rows': sum(1 for r in p['rows'] if r['status'] == 'unchanged'),
        'unparsed_rows': sum(1 for r in p['rows'] if r['status'] == 'unparsed') + len(p['unparsed_lines']),
        'number_changes': len(numbers), 'date_changes': len(dates), 'text_changes': text_changes,
        'unknown_values': sum(1 for x in pairs if x['before'] is None or x['after'] is None),
        'max_abs_relative_change': max(rel) if rel else None,
        'max_abs_day_difference': max(days) if days else None,
        'date_only': bool(dates) and not numbers and not text_changes,
        'rows': p['rows'],
    }


def to_record(value):
    """JSON-ready copy: Decimal and date become strings (relative changes rounded to 8 places)."""
    if isinstance(value, dict):
        return {k: (format(v.quantize(Decimal('0.00000001')), 'f') if k in ('relative_change', 'max_abs_relative_change') and v is not None
                    else to_record(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [to_record(v) for v in value]
    if isinstance(value, Decimal):
        return format(value, 'f')
    if isinstance(value, date):
        return value.isoformat()
    return value
