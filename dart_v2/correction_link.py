"""DART-009B: link a correction disclosure to its original (pure functions, no network, no file writes).

Evidence is the DART viewer version list (`<select id="family">` on dsaf001/main.do), read on both the
correction page and the original page (DART-009A, accepted in DART-009A-REVIEW). Nothing is inferred
from titles or dates: without that two-way list the relation stays on hold.

States (docs/DART-009-DESIGN.md 2.1):
- confirmed: exactly one non-correction version, and that version's own list names the correction.
- candidate: more than one non-correction version, or the two lists do not agree (or the original page
  could not be read / recognised).
- unresolved: the correction page has no recognisable list, the correction is not in it, or no
  non-correction version is listed.

Records: a confirmed link becomes a `disclosure_relation` record, key `<correction>:corrects`, revision 1.
A held link (candidate / unresolved) becomes an internal hold record and is not exported.
NOTE: the revision rule for hold -> confirmed is still to be confirmed with the central contract owner
(DART-009A-REVIEW 3). Until then the relation record is emitted only once, when it is first confirmed,
with revision 1. This may change when the central answer arrives.
"""
import html
import json
import re

FAMILY = re.compile(r'<select\b[^>]*\bid\s*=\s*["\']family["\'][^>]*>(.*?)</select>', re.S | re.I)
OPTION = re.compile(r'<option\b([^>]*)>(.*?)</option>', re.S | re.I)
VALUE = re.compile(r'\bvalue\s*=\s*["\']([^"\']*)["\']', re.I)
RECEIPT_VALUE = re.compile(r'^rcpNo=(\d{14})$')
LABEL = re.compile(r'^(\d{4}\.\d{2}\.\d{2})\s*(\[[^\]]*정정\])?\s*(\S.*)$')
RECEIPT = re.compile(r'^\d{14}$')
EVIDENCE_KEYS = ('source', 'url', 'read_at_utc', 'html_sha256', 'element', 'line')
ELEMENT = 'select#family'


class RelationError(ValueError):
    """A relation the book must refuse. `code` is one of self_reference, cycle, order, immutable."""

    def __init__(self, code, message):
        super().__init__(f'{code}: {message}')
        self.code = code


def _text(fragment):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', '', fragment)).replace('\xa0', ' ')).strip()


def parse_family(html_text):
    """{'error': None|'family_missing'|'family_format', 'line', 'versions': [...]}.

    Each version: {'receipt', 'date_text', 'is_correction', 'title', 'selected'}. The `value="null"`
    placeholder is skipped. A list with no real version is 'family_format'. The date text is kept for
    the record only; dates are compared by receipt prefix, never by this text.
    """
    m = FAMILY.search(html_text)
    if not m:
        return {'error': 'family_missing', 'line': None, 'versions': []}
    line = html_text.count('\n', 0, m.start()) + 1
    versions = []
    for opt in OPTION.finditer(m.group(1)):
        value = VALUE.search(opt.group(1))
        if value and value.group(1) == 'null':
            continue
        rv = RECEIPT_VALUE.match(value.group(1)) if value else None
        label = LABEL.match(_text(opt.group(2)))
        if not rv or not label:
            return {'error': 'family_format', 'line': line, 'versions': []}
        versions.append({'receipt': rv.group(1), 'date_text': label.group(1), 'is_correction': bool(label.group(2)),
                         'title': label.group(3), 'selected': bool(re.search(r'\bselected\b', opt.group(1), re.I))})
    if not versions:
        return {'error': 'family_format', 'line': line, 'versions': []}
    return {'error': None, 'line': line, 'versions': versions}


def judge(correction_rcp, correction_family, original_family=None):
    """{'status', 'reason', 'original', 'candidates', 'prior_revisions'} from parsed version lists."""
    out = {'status': 'unresolved', 'reason': None, 'original': None, 'candidates': [], 'prior_revisions': []}
    if correction_family['error']:
        return dict(out, reason=correction_family['error'])
    receipts = [v['receipt'] for v in correction_family['versions']]
    if correction_rcp not in receipts:
        return dict(out, reason='correction_not_listed')
    originals = sorted(v['receipt'] for v in correction_family['versions'] if not v['is_correction'])
    if not originals:
        return dict(out, reason='no_original_version')
    if len(originals) > 1:
        return dict(out, status='candidate', reason='multiple_originals', candidates=originals)
    original = originals[0]
    held = dict(out, status='candidate', candidates=[original])
    if original_family is None:
        return dict(held, reason='original_not_read')
    if original_family['error']:
        return dict(held, reason=f"original_{original_family['error']}")
    if correction_rcp not in [v['receipt'] for v in original_family['versions']]:
        return dict(held, reason='reverse_mismatch')
    prior = sorted(v['receipt'] for v in correction_family['versions']
                   if v['is_correction'] and original < v['receipt'] < correction_rcp)
    return dict(out, status='confirmed', reason=None, original=original, prior_revisions=prior)


def build_relation(correction_rcp, judgement, *, reason_text=None, evidence=(), body_original_date=None):
    """DESIGN 2.2 payload. `corrects_document_id` is set only when confirmed, otherwise None.

    `body_original_date` is the ISO date the correction body names for the original (None if the body
    does not say). It is compared with the original receipt's first 8 digits; an unknown date gives
    None (not a mismatch), and a mismatch only adds a warning, never a different status.
    """
    for item in evidence:
        missing = [k for k in EVIDENCE_KEYS if k not in item]
        if missing:
            raise ValueError(f'evidence lacks {missing}')
    confirmed = judgement['status'] == 'confirmed'
    original = judgement['original'] if confirmed else None
    matches = None
    if body_original_date and original:
        matches = body_original_date.replace('-', '') == original[:8]
    return {
        'correction_document_id': correction_rcp,
        'status': judgement['status'],
        'hold_reason': None if confirmed else judgement['reason'],
        'corrects_document_id': original,
        'prior_revisions': list(judgement['prior_revisions']) if confirmed else [],
        'candidates': [] if confirmed else list(judgement['candidates']),
        'reason_text': reason_text,
        'evidence': [dict(item) for item in evidence],
        'checks': {'body_original_date': body_original_date, 'body_date_matches_receipt': matches},
        'warnings': ['body_date_mismatch'] if matches is False else [],
    }


def relation_key(correction_rcp):
    return f'{correction_rcp}:corrects'


def record(payload):
    """A confirmed payload -> exportable relation record; a held one -> internal hold record."""
    key = relation_key(payload['correction_document_id'])
    if payload['status'] == 'confirmed':
        # revision 1 on first confirmation; see the module note on the pending central revision rule.
        return {'record_type': 'disclosure_relation', 'producer_record_id': key, 'revision': 1, 'payload': payload}
    return {'record_type': 'relation_hold', 'producer_record_id': key, 'export': False, 'payload': payload}


def _canonical(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class RelationBook:
    """In-memory relation ledger with the DESIGN 3.1 rules.

    - R-self: a document cannot correct itself (rejected).
    - R-cycle: a relation that closes a cycle is rejected; existing relations stay.
    - R-order: the original receipt must sort before the correction receipt (rejected otherwise).
    - R-original: an "original" that the book knows as a correction is demoted to a candidate hold.
    - R-latest: the latest correction of an original is the one with the greatest receipt, whatever the
      order in which relations arrive.
    - R-immutable: the same key with the same content is a no-op; different content is an error. A later
      hold for a key that is already confirmed does not downgrade it ('kept_confirmed').
    Holds never touch `analyses` or the effective document of an original.
    """

    def __init__(self, analyses=None):
        self.relations = {}   # key -> confirmed payload
        self.holds = {}       # key -> held payload
        self.analyses = dict(analyses or {})

    def _edges(self):
        return {p['correction_document_id']: p['corrects_document_id'] for p in self.relations.values()}

    def _corrections(self):
        return {p['correction_document_id'] for p in (*self.relations.values(), *self.holds.values())}

    def add(self, payload):
        """Returns 'added', 'unchanged', 'held', 'demoted', 'promoted' or 'kept_confirmed'; raises RelationError."""
        c = payload['correction_document_id']
        if not RECEIPT.match(c):
            raise ValueError(f'bad correction receipt: {c}')
        key = relation_key(c)
        if key in self.relations:
            if payload['status'] != 'confirmed':
                return 'kept_confirmed'
            if _canonical(self.relations[key]) == _canonical(payload):
                return 'unchanged'
            raise RelationError('immutable', f'{key} already holds different content')
        if payload['status'] != 'confirmed':
            self.holds[key] = payload
            return 'held'
        o = payload['corrects_document_id']
        if not o or not RECEIPT.match(o):
            raise ValueError(f'bad original receipt: {o}')
        if o == c:
            raise RelationError('self_reference', f'{c} corrects itself')
        edges, node, seen = self._edges(), o, set()
        while node in edges and node not in seen:
            seen.add(node)
            node = edges[node]
            if node == c:
                raise RelationError('cycle', f'{c} -> {o} closes a cycle')
        if o >= c:
            raise RelationError('order', f'original {o} does not precede correction {c}')
        if o in self._corrections():
            held = dict(payload, status='candidate', hold_reason='original_is_correction',
                        corrects_document_id=None, prior_revisions=[], candidates=[o])
            self.holds[key] = held
            return 'demoted'
        promoted = self.holds.pop(key, None) is not None
        self.relations[key] = payload
        return 'promoted' if promoted else 'added'

    def corrections_of(self, original):
        return sorted(p['correction_document_id'] for p in self.relations.values()
                      if p['corrects_document_id'] == original)

    def latest_correction(self, original):
        chain = self.corrections_of(original)
        return chain[-1] if chain else None

    def effective_document(self, original):
        """The latest confirmed correction of `original`, else `original` itself. Holds do not count."""
        return self.latest_correction(original) or original
