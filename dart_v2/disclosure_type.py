"""DART-007A: deterministic disclosure type classification from the title only (no AI, no network).

Rules live in fixtures/dart007_type_rules.json. Correction detection reuses the DART-003 rule
(earnings.CORRECTION: [기재정정] / [첨부정정] and the parenthesized forms).
"""

import argparse
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

from .earnings import CORRECTION, MARKET, SEPARATOR


FIXTURES = Path(__file__).with_name('fixtures')
RULES = FIXTURES / 'dart007_type_rules.json'
CRITERIA_TYPES = ('trading_halt', 'embezzlement_breach', 'dividend', 'treasury_retirement', 'treasury_acquisition',
                  'merger_subsidiary_full', 'restructuring', 'largest_shareholder_change', 'rights_issue_paid',
                  'bonus_issue', 'convertible_bond', 'contract_termination', 'litigation', 'acquisition_subsidiary',
                  'supply_contract', 'facility_investment', 'correction', 'other')
# Bracketed markers removed to get the base title. Only DART-003 corrections set the correction flag.
MARKER = re.compile(r'^\s*[\[(]\s*(기재\s*정정|첨부\s*정정|첨부\s*추가|발행\s*조건\s*확정|정정\s*명령\s*부과)\s*[\])]\s*')
# NFKC turns the Hangul compatibility dot (U+318D) into U+119E, the form DART titles carry after normalization.
DOTS = re.compile('[ᆞㆍ·・•‧∙]')


def load_rules(path=RULES):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    rules = data['rules']
    for rule in rules:
        if (rule.get('type') not in CRITERIA_TYPES or rule['type'] in ('correction', 'other') or
                not rule.get('any') or not all(isinstance(k, str) and k for k in rule['any']) or
                not all(isinstance(k, str) and k for k in rule.get('none', []))):
            raise ValueError(f'invalid type rule: {rule!r}')
    return rules


def split_title(title):
    """Return (base title, markers, correction flag). The company prefix ("회사 - ") and market tag are removed."""
    text = unicodedata.normalize('NFKC', title or '').replace('\n', ' ').strip()
    text = MARKET.sub('', text).strip()
    parts = SEPARATOR.split(text, maxsplit=1)
    if len(parts) == 2 and not MARKER.match(parts[0]):
        text = parts[1].strip()
    markers, correction = [], False
    while match := MARKER.match(text):
        marker = re.sub(r'\s+', '', match[1])
        markers.append(marker)
        correction = correction or bool(CORRECTION.match(f'[{marker}]'))
        text = text[match.end():].strip()
    return text, markers, correction


def normalized(text):
    return DOTS.sub('', re.sub(r'\s+', '', unicodedata.normalize('NFKC', text)))


def classify(title, rules=None):
    """Type keys for a disclosure title, in rule order; 'correction' is appended for corrections.

    A title matching no rule is ['other'], or ['correction'] when it is only known to be a correction.
    """
    rules = load_rules() if rules is None else rules
    base, _, correction = split_title(title)
    key = normalized(base)
    types = []
    for rule in rules:
        if any(word in key for word in rule['any']) and not any(word in key for word in rule.get('none', [])):
            if rule['type'] not in types:
                types.append(rule['type'])
            if rule.get('exclusive'):
                break
    if correction:
        types.append('correction')
    return types or ['other']


def fixture_titles():
    """Titles already in the worktree fixtures. Nothing is downloaded."""
    titles = []
    for case in json.loads((FIXTURES / 'dart005_cases.json').read_text(encoding='utf-8')):
        titles.append(('dart005_cases', case['receipt'], case['title']))
    for case in json.loads((FIXTURES / 'dart006_inputs.json').read_text(encoding='utf-8'))['cases']:
        titles.append(('dart006_inputs', case['receipt'], case['title']))
    for name in ('sample_rss.xml', 'earnings_rss_b.xml'):
        for item in ElementTree.parse(FIXTURES / name).getroot().iter('item'):
            titles.append((name, (item.findtext('link') or '').strip(), item.findtext('title') or ''))
    return titles


def frequency(titles, rules=None):
    rules = load_rules() if rules is None else rules
    bases, types, markers, other = Counter(), Counter(), Counter(), []
    corrections = 0
    for source, receipt, title in titles:
        base, found, correction = split_title(title)
        bases[normalized(base)] += 1
        markers.update(found)
        corrections += correction
        result = classify(title, rules)
        types.update(result)
        if 'other' in result or result == ['correction']:
            other.append({'source': source, 'receipt': receipt, 'title': title, 'types': result})
    return {'titles': len(titles), 'corrections': corrections, 'markers': dict(markers),
            'base_titles': dict(bases.most_common()), 'types': {t: types[t] for t in CRITERIA_TYPES},
            'unclassified': other}


def main():
    parser = argparse.ArgumentParser(description='DART-007A title type frequency from worktree fixtures')
    parser.add_argument('command', choices=('frequency',))
    parser.parse_args()
    print(json.dumps(frequency(fixture_titles()), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
