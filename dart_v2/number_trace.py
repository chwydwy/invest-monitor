"""Trace every number in a summary back to the fixed disclosure input (DART-006B1).

Literal matching only: no unit conversion and no arithmetic. Thousands separators are ignored and
dates are compared in ISO form (2026-12-04, 2026.12.04 and 2026년 12월 4일 are the same date).
Two-digit-year dates ('26.10.30.) are matched as written, without adding a century.
"""

import re


DATE = re.compile(r'(?<!\d)(\d{4})\s*(?:-|\.|년)\s*(\d{1,2})\s*(?:-|\.|월)\s*(\d{1,2})(?:\s*일)?(?!\d)')
SHORT_DATE = re.compile(r"'(\d{2}\.\d{1,2}\.\d{1,2})\.?(?!\d)")  # '26.10.30. kept literal, no century added
TIME = re.compile(r'(?<![\d:])(\d{1,2}:\d{2})(?![\d:])')
UNITS = ('조 원', '조원', '억 원', '억원', '백만 원', '백만원', '천 원', '천원', '만 원', '만원', '원', '%p', '%',
         '만주', '주', '개월', '년', '일', '배', '회', '명', '건', '개', '조', '억', '만', 'KRW', 'USD')
NUMBER = re.compile(r'(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(?![\d,])(?:\s*(' +
                    '|'.join(re.escape(u) for u in UNITS) + '))?')


def plain(number):
    return number.replace(',', '')


def iso_dates(text):
    return re.sub(DATE, lambda m: f'{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}', text)


def strip_separators(text):
    return re.sub(r'(?<=\d),(?=\d{3}(?!\d))', '', text)


def found(token, text):
    return re.search(r'(?<![\d.])' + re.escape(token) + r'(?![\d]|\.\d)', text) is not None


def extract(summary):
    """Dates, times and numbers in the summary, with the unit written right after a number."""
    items = []
    for m in DATE.finditer(summary):
        items.append({'kind': 'date', 'text': m[0], 'value': f'{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}',
                      'unit': None, 'span': m.span()})
    rest = DATE.sub(lambda m: ' ' * len(m[0]), summary)
    for m in SHORT_DATE.finditer(rest):
        items.append({'kind': 'date', 'text': m[0], 'value': "'" + m[1], 'unit': None, 'span': m.span()})
    rest = SHORT_DATE.sub(lambda m: ' ' * len(m[0]), rest)
    for m in TIME.finditer(rest):
        items.append({'kind': 'time', 'text': m[0], 'value': m[1], 'unit': None, 'span': m.span()})
    rest = TIME.sub(lambda m: ' ' * len(m[0]), rest)
    for m in NUMBER.finditer(rest):
        value = plain(m[1]) + (m[2] or '')
        unit = m[3].replace(' ', '') if m[3] else None
        # Bare small integers without a unit are list markers or item numbers, not facts.
        if unit is None and not m[2] and len(value) < 4:
            continue
        items.append({'kind': 'number', 'text': m[0].strip(), 'value': value, 'unit': unit, 'span': m.span()})
    return sorted(items, key=lambda item: item['span'])


def trace(summary, source):
    """Return every traced item with a status and the verified list for the B2 Decision input.

    supported           the value is in the input, and the unit written in the summary is on the same input line
    unit_unconfirmed    the value is in the input, but not on a line that also shows the written unit
    unsupported_number  the value is not in the input as written
    """
    lines = [iso_dates(strip_separators(line)) for line in source.splitlines()]
    whole = '\n'.join(lines)
    items = []
    for item in extract(summary):
        value, unit = item['value'], item['unit']
        if not found(value, whole):
            status = 'unsupported_number'
        elif unit is None or any(found(value, line) and unit in line.replace(' ', '') for line in lines):
            status = 'supported'
        else:
            status = 'unit_unconfirmed'
        items.append({key: item[key] for key in ('kind', 'text', 'value', 'unit')} | {'status': status})
    verified, seen = [], set()
    for item in items:
        pair = (item['value'], item['unit'])
        if item['status'] == 'supported' and pair not in seen:
            seen.add(pair)
            verified.append({'value': item['value'], 'unit': item['unit'], 'kind': item['kind']})
    counts = {s: sum(i['status'] == s for i in items) for s in ('supported', 'unit_unconfirmed', 'unsupported_number')}
    return {'items': items, 'counts': counts, 'verified': verified}
