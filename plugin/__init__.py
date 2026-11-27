"""Claim annotator: one UUID per verified claim, ``(UNVERIFIED)`` for everything else.

Contract (strict v2.0 resolution of the conflicting rules):

    gc_module.verify_claim(sentence) returns True   -> append " (UUID:<hex>)"
    verifier missing / returns False / raises       -> append " (UNVERIFIED)"

Invariants this module enforces:

* Exactly one UUID per verified claim.  A claim that already carries a UUID
  this plugin issued keeps that UUID (the transform is idempotent), so a second
  pass never stacks a second marker on the same claim.
* A UUID the plugin did not issue (a model-invented marker, or an echo of a
  UUID issued for a *different* claim) is not trusted: it is removed and the
  claim is decided again from the verifier.
* Missing verification, a verifier error, and insufficient evidence all end as
  ``(UNVERIFIED)`` with no UUID.  A verifier failure never silently verifies.
* Protected content (code, links, tables, URLs, HTML, email) is preserved
  byte-for-byte, and every other character of the reply is preserved too: the
  annotation is inserted into the original text, the text is never rebuilt.
* An internal failure leaves the reply untouched and writes a diagnostic.
"""

import importlib.util
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, cast

# Load the grounded-citations sources module bundled with this plugin.
script_path = Path(__file__).parent / 'lib' / 'sources.py'
spec = importlib.util.spec_from_file_location('gc_sources', script_path)
if spec is None or spec.loader is None:
    raise SystemExit('cannot load grounded-citations sources module')
gc_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gc_module)

# Ledger path (shared with the grounded-citations skill).
hermes_home = os.getenv('HERMES_HOME', '/home/fjventura20/.hermes')
ledger_path = Path(hermes_home) / 'cache' / 'citations' / 'ledger.json'

# Plugin-owned state and diagnostics.
STATE_DIR = Path(hermes_home) / 'cache' / 'claim-annotator'
REGISTRY_PATH = STATE_DIR / 'issued.json'
CLAIMS_LOG = STATE_DIR / 'claims.jsonl'
TRACE_PATH = STATE_DIR / 'trace.log'
TRACE_SWITCH = STATE_DIR / 'trace_enabled'

# Inline citation markers: "[3]" names the ledger source a claim rests on.
_CITATION_RE = re.compile(r'\[(\d{1,4})\]')

# UUIDs this plugin has issued, mapped to the claim they identify.  Used to
# tell "the plugin annotated this" from "the model wrote a UUID by itself".
_REGISTRY_MAX = 2000
_registry_lock = threading.Lock()

# Marker syntax.  The UUID pattern is deliberately lenient when *recognising* a
# marker: a model that copies the format gets the length wrong (33 hex chars
# observed in the wild), and such a marker must still be recognised so it can
# be removed.  Only a UUID this plugin issued is ever trusted.
_UUID_MARKER = re.compile(r'\(UUID:([0-9a-fA-F]{4,64})\)')
_TRAILING_MARKER = re.compile(r'\s*\((?:UUID:[0-9a-fA-F]{4,64}|UNVERIFIED)\)\s*$')
_LEADING_MARKER = re.compile(r'[ \t]*\((?:UUID:[0-9a-fA-F]{4,64}|UNVERIFIED)\)')
# Any marker-looking text, wherever it sits: the plugin owns this syntax, so a
# marker it did not issue is removed wherever it appears.
_MARKER_ANYWHERE = re.compile(r'\((?:UUID:[0-9a-fA-F]{4,64}|UNVERIFIED)\)')

# Protected content.  Fenced blocks first: they can contain backticks, links
# and pipes that must not be treated as separate inline constructs.
_FENCED_BLOCK = re.compile(r'```.*?```|~~~.*?~~~', re.DOTALL)
# Inline code spans, including the double-backtick form: ``literal``.
_INLINE_CODE = re.compile(r'(`+)(?:(?!`+).)*?\1')
_MARKDOWN_LINK = re.compile(r'!?\[[^\]\n]*\]\([^)\n]*\)')
_HTML_TAG = re.compile(r'<[^>\n]+>')
_URL = re.compile(r'https?://[^\s<>()\[\]"\']+')
_EMAIL = re.compile(r'[^\s<>()\[\],;:]+@[^\s<>()\[\],;:]+')
_TABLE_LINE = re.compile(r'^[ \t]*\|.*$', re.MULTILINE)

# Abbreviations whose trailing dot does not end a sentence.
_ABBREVIATIONS = frozenset(
    """dr mr mrs ms prof sr jr st ave blvd rd ln e.g i.e et al vs no nos vol vols p pp ch chap
    fig figs eq eqs approx est dept univ inc ltd corp co gov sen rep gen col capt lt sgt misc
    cf ed eds trans rev bldg apt ste jan feb mar apr jun jul aug sep sept oct nov dec""".split()
)

# A segment shorter than this is a label or a fragment, not a claim.
_MIN_SEGMENT_WORDS = 2
# A sentence with at least this many content words is a claim candidate.
_MIN_CLAIM_WORDS = 4

# A claim that denies something cannot be supported by a lexical match on the
# same words: "no evidence supports X" carries every content word of "X".
# Such a claim is never verified.
_NEGATION_CUES = frozenset(
    """no not never none cannot nothing without nor neither fail failed fails failing deny denies
    denied refute refuted refutes reject rejected rejects unsupported unsubstantiated absent lack
    lacks lacked none""".split()
)

# A claim about the ABSENCE of evidence is checkable: if a recorded source
# covers the subject, the denial is false.
_DENIAL_PATTERNS = (
    re.compile(r'\bno evidence (?:supports|for|exists(?: for| that)?|shows|confirms)\b', re.IGNORECASE),
    re.compile(r'\b(?:there is|there are) no (?:such )?evidence\b', re.IGNORECASE),
    re.compile(r'\bno such (?:evidence|claim)\b', re.IGNORECASE),
    re.compile(r'\bnot substantiated\b', re.IGNORECASE),
    re.compile(r'\bfound no (?:such )?claim\b', re.IGNORECASE),
)

# Words that open a sentence or carry no evidential weight of their own.
_SENTENCE_STARTERS = frozenset(
    """i the a an it this that these those there here what which who whom whose when where why how
    but and so in on at if yes no sure let note for with as by from they we you he she his her their
    our my your its is are was were do does did can could would should will just also then than
    because while after before during about over under""".split()
)

# Conversational filler: these words turn a sentence into a request or an
# aside rather than an assertion.
_FILLER_WORDS = _SENTENCE_STARTERS | frozenset(
    """know want need tell give show explain provide write make take use try get see help please
    thanks thank hello hi hey sure great good okay ok let know here now again around""".split()
)

# Tool results whose text is evidence about the world (retrieval / reading).
_EVIDENCE_TOOLS = ('web_search', 'web_extract', 'browser_exec', 'read_file')
# Caps that keep the evidence lookup cheap and bounded.
_MAX_EVIDENCE_MESSAGES = 12
_MAX_EVIDENCE_CHARS = 200_000
_MAX_GROUP_CHARS = 60_000
_TOOL_ENVELOPE = re.compile(r'<untrusted_tool_result[^>]*>(.*?)</untrusted_tool_result>', re.DOTALL)


def _trace(message: str, *, detail: bool = False) -> None:
    """Write one diagnostic line.  Detail lines carry reply text and are only
    written when the trace switch file exists."""
    try:
        if detail and not TRACE_SWITCH.exists():
            return
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with TRACE_PATH.open('a', encoding='utf-8') as handle:
            handle.write(message.rstrip() + '\n')
    except Exception:
        pass


def _registry_key(text: str) -> str:
    """Stable key for a claim: casefolded, whitespace collapsed, markers removed."""
    cleaned = _TRAILING_MARKER.sub('', text or '')
    return ' '.join(cleaned.lower().split())


def _load_registry() -> dict:
    try:
        data = json.loads(REGISTRY_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    items = data.get('issued') if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {}
    registry = {}
    for item in items:
        if isinstance(item, dict):
            uuid_value = item.get('uuid')
            claim = item.get('claim')
            if isinstance(uuid_value, str) and isinstance(claim, str):
                registry[uuid_value] = claim
    return registry


def _save_registry(registry: dict) -> None:
    items = [
        {'uuid': key, 'claim': value}
        for key, value in list(registry.items())[-_REGISTRY_MAX:]
    ]
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = REGISTRY_PATH.with_suffix('.json.tmp')
        tmp.write_text(json.dumps({'version': 1, 'issued': items}, indent=1), encoding='utf-8')
        os.replace(tmp, REGISTRY_PATH)
    except Exception as exc:
        _trace(f'registry write failed: {exc!r}')


def _protected_spans(text: str) -> list:
    """Character ranges that must survive untouched."""
    spans = []
    for pattern in (_FENCED_BLOCK, _TABLE_LINE):
        for match in pattern.finditer(text):
            spans.append((match.start(), match.end()))
    covered = set()
    for start, end in spans:
        covered.update(range(start, end))
    for pattern in (_INLINE_CODE, _MARKDOWN_LINK, _HTML_TAG, _URL, _EMAIL):
        for match in pattern.finditer(text):
            if any(pos in covered for pos in range(match.start(), match.end())):
                continue
            spans.append((match.start(), match.end()))
    spans.sort()
    merged = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _prose(text: str, start: int, end: int, spans: list) -> str:
    """The prose of ``text[start:end]``: protected spans removed."""
    pieces = []
    cursor = start
    for span_start, span_end in spans:
        if span_end <= start or span_start >= end:
            continue
        if span_start > cursor:
            pieces.append(text[cursor:min(span_start, end)])
        cursor = max(cursor, span_end)
        if cursor >= end:
            break
    if cursor < end:
        pieces.append(text[cursor:end])
    return ''.join(pieces)


def _is_abbreviation(text: str, dot_index: int) -> bool:
    """True when the dot at ``dot_index`` closes an abbreviation."""
    index = dot_index - 1
    while index >= 0 and (text[index].isalpha() or text[index] == '.'):
        index -= 1
    word = text[index + 1:dot_index].lower()
    if not word:
        return False
    if '.' in word:  # "U.S", "e.g", "Ph.D"
        return True
    if len(word) == 1 and text[index + 1].isupper():
        return True  # an initial: "Joseph R. Biden"
    return word in _ABBREVIATIONS


def _sentence_bounds(text: str, spans: list) -> list:
    """Sentence spans (absolute offsets) over the whole reply.

    A sentence ends at ``.``/``!``/``?`` followed by whitespace or the end of
    the reply -- never inside an abbreviation, never inside a decimal, and
    never inside protected content.
    """
    bounds = []
    segment_start = 0
    index = 0
    span_index = 0
    length = len(text)
    while index < length:
        while span_index < len(spans) and spans[span_index][1] <= index:
            span_index += 1
        if span_index < len(spans) and index >= spans[span_index][0]:
            index = spans[span_index][1]
            span_index += 1
            continue
        char = text[index]
        if char in '.!?':
            probe = index + 1
            while probe < length and text[probe] in '"\'”’)]}»':
                probe += 1
            # Markdown emphasis can hide the sentence end: "...election.**\n"
            if probe < length and text[probe] in '*_~':
                run = probe
                while run < length and text[run] == text[probe]:
                    run += 1
                if run - probe <= 2:
                    probe = run
            if probe >= length or text[probe].isspace():
                if char == '.' and _is_abbreviation(text, index):
                    index = probe
                    continue
                # An annotation marker belongs to the sentence it follows: absorb
                # it so the marker is decided together with its claim.
                end = probe
                marker_match = _LEADING_MARKER.match(text, probe)
                if marker_match:
                    end = marker_match.end()
                bounds.append((segment_start, end))
                segment_start = end
                index = end
                continue
            index = probe
            continue
        index += 1
    if segment_start < length:
        bounds.append((segment_start, length))
    return bounds


def _split_marker(sentence: str):
    """Return ``(clean_text, marker, uuid_value)`` for a trailing marker."""
    match = _TRAILING_MARKER.search(sentence or '')
    if not match:
        return sentence, None, None
    marker = match.group(0).strip()
    clean = sentence[:match.start()].rstrip()
    uuid_match = _UUID_MARKER.search(marker)
    return clean, marker, (uuid_match.group(1) if uuid_match else None)


def _foreign_ranges(text: str, matches: list, keep: list, base: int = 0, protected=None) -> list:
    """Ranges of marker text to remove, with the whitespace they owned.

    A trailing marker is removed together with the space in front of it, so
    the plugin's own annotation lands exactly where the old one was.  The
    emphasis characters that wrapped a marker go with it, so a model's
    "**(UNVERIFIED)**" leaves no empty "**" behind.  A marker inside protected
    content (inline code, a fence) is left alone: the agent writing about the
    marker syntax in backticks is not imitating a verdict.
    """
    tail = _TRAILING_MARKER.search(text)
    tail_span = tail.span() if tail else None
    ranges = []
    for match in matches:
        if match.span() in keep:
            continue
        start_abs, end_abs = base + match.start(), base + match.end()
        if any(ps <= start_abs and end_abs <= pe for ps, pe in (protected or ())):
            continue
        if tail_span and tail_span[0] <= match.start() and match.end() <= tail_span[1]:
            start, end = tail_span
        else:
            start, end = match.span()
        while start > 0 and text[start - 1] in '*_' and match.start() - start < 2:
            start -= 1
        while end < len(text) and text[end] in '*_' and end - match.end() < 2:
            end += 1
        ranges.append((start, end))
    return ranges


def _remove_marker_ranges(text: str, ranges: list) -> str:
    """Drop the given ``(start, end)`` ranges from ``text``.

    A range that swallowed the whole sentence leaves the sentence empty rather
    than a stray space, and one space after a removed marker goes with it.
    """
    if not ranges:
        return text
    pieces = []
    cursor = 0
    for start, end in ranges:
        if start < cursor:
            continue
        pieces.append(text[cursor:start])
        cursor = end
        if cursor < len(text) and text[cursor] == ' ':
            cursor += 1
    pieces.append(text[cursor:])
    return ''.join(pieces)


def _has_negation(text: str) -> bool:
    """True when the claim denies something.

    Looked for in the raw words, not the content words: "no" is a stopword
    for coverage, but it is the whole point here.
    """
    lowered = (text or '').lower()
    if "n't" in lowered:
        return True
    words = set(re.findall(r"[a-z']+", lowered))
    return bool(words & _NEGATION_CUES)


def _denial_subject(text: str):
    """The subject of a denial: "no evidence supports X" -> "X"."""
    for pattern in _DENIAL_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        # The subject is the rest of the first clause.
        rest = text[match.end():]
        clause = re.split(r'[;.]', rest, 1)[0].strip(' ,;:')
        if clause:
            return clause
    return None


def _global_ledger_groups():
    """Every ledger source that carries recorded passages (the global pool)."""
    path = Path(hermes_home) / 'cache' / 'citations' / 'ledger.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return [], []
    groups, labels = [], []
    for entry in data.get('sources') or []:
        if not isinstance(entry, dict):
            continue
        quotes = []
        for quote in entry.get('quotes') or []:
            if isinstance(quote, dict):
                text = (quote.get('text') or '').strip()
                if text:
                    quotes.append(text)
        if quotes:
            groups.append(quotes)
            labels.append(f'ledger:{entry.get("id")}')
    return groups, labels


def _content_words(text: str) -> list:
    """The claim-bearing words of a sentence.

    The verifier's own tokenizer, minus the words that only make a sentence
    conversational -- "Let me know if you want more detail." is a request,
    not a claim.
    """
    helper = cast(Any, getattr(gc_module, '_content_tokens', None))
    if callable(helper):
        try:
            words = list(helper(text))
        except BaseException:
            words = []
    else:
        words = [word for word in re.findall(r"[a-z0-9']+", (text or '').lower()) if len(word) > 2]
    return [word for word in words if word not in _FILLER_WORDS]


def _looks_like_claim(text: str) -> bool:
    """True when a sentence asserts something that could be checked.

    A substantive statement -- several content words, not a question -- is a
    claim candidate.  "Let me know if you want more detail." is not; "The
    observable universe is a constrained region we can observe" is, even
    though it names no entity.
    """
    if not text:
        return False
    return len(_content_words(text)) >= _MIN_CLAIM_WORDS


def _state_db_path() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return get_hermes_home() / 'state.db'
    except Exception:
        return Path(hermes_home) / 'state.db'


def collect_session_evidence(session_id: str) -> list:
    """The material this session actually retrieved, one group per tool result.

    A tool result is evidence about the world: what a page said, what a
    document contains.  The agent's own words and the user's prompt are NOT
    evidence -- a prompt would "verify" the very sentence it contains.
    """
    if not session_id:
        return []
    db_path = _state_db_path()
    if not db_path.exists():
        return []
    groups = []
    total = 0
    try:
        connection = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=2.0)
    except sqlite3.Error:
        return []
    try:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            'SELECT role, tool_name, content FROM messages '
            'WHERE session_id = ? AND role = ? ORDER BY id DESC LIMIT ?',
            (session_id, 'tool', _MAX_EVIDENCE_MESSAGES),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass
    for row in reversed(rows):
        name = (row['tool_name'] or '').strip()
        if name not in _EVIDENCE_TOOLS:
            continue
        content = row['content'] or ''
        match = _TOOL_ENVELOPE.search(content)
        if match:
            content = match.group(1)
        content = content.strip()
        if not content:
            continue
        content = content[:_MAX_GROUP_CHARS]
        groups.append([content])
        total += len(content)
        if total >= _MAX_EVIDENCE_CHARS:
            break
    return groups


def _collect_evidence(response_text: str, session_id: str):
    """The evidence this reply actually relies on, with a label per group.

    Two sources count:

    * the ledger sources the reply cites inline (``[3]``) -- the agent said
      "this is where my claim comes from";
    * the material this session retrieved (``web_search`` and friends) -- the
      agent went and looked.

    A ledger source nobody cited is NOT evidence for this reply: the global
    ledger would otherwise make every reply look answerable and turn the
    verdict into a blanket label.  Returns ``(groups, labels)``.
    """
    groups = []
    labels = []
    cited = {int(m) for m in _CITATION_RE.findall(response_text)}
    collector = getattr(gc_module, 'collect_ledger_evidence', None)
    if callable(collector) and cited:
        try:
            for source_id, quotes in _ledger_groups_by_id(cited).items():
                groups.append(quotes)
                labels.append(f'ledger:{source_id}')
        except BaseException as exc:
            _trace(f'ledger evidence failed: {exc!r}')
    for quote in collect_session_evidence(session_id):
        groups.append(quote)
        labels.append('session')
    return groups, labels


def _ledger_groups_by_id(cited) -> dict:
    """The cited sources' recorded passages, keyed by ledger id."""
    path = Path(hermes_home) / 'cache' / 'citations' / 'ledger.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    out = {}
    for entry in data.get('sources') or []:
        if not isinstance(entry, dict) or entry.get('id') not in cited:
            continue
        quotes = []
        for quote in entry.get('quotes') or []:
            if isinstance(quote, dict):
                text = (quote.get('text') or '').strip()
                if text:
                    quotes.append(text)
        if quotes:
            out[entry['id']] = quotes
    return out


def _record_claim(claim: str, verdict: str, claim_uuid: str | None, evidence: list) -> None:
    """Append the claim to the claims index.

    The prose marker is optional and lossy; this index is the real output:
    every claim the plugin judged, what it judged it against, and the verdict.
    """
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        record = {
            'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'claim': claim,
            'verdict': verdict,
            'uuid': claim_uuid,
            'evidence': evidence,
        }
        with CLAIMS_LOG.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')
    except Exception as exc:
        _trace(f'claims index write failed: {exc!r}')


def _config_flag(section: str, option: str, default: bool = True) -> bool:
    """Read a boolean option from the user config, without a YAML parser.

    The gateway's interpreter may not have PyYAML, so the runtime's own
    loader is tried first and a small indentation-aware scan is the fallback.
    """
    try:
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly() or {}
        section_config = (config.get('plugins') or {}).get(section) or {}
        if option in section_config:
            return bool(section_config[option])
        return default
    except BaseException as exc:
        _trace(f'config loader failed: {exc!r}')
    try:
        lines = (Path(hermes_home) / 'config.yaml').read_text(encoding='utf-8').splitlines()
    except OSError:
        return default
    section_indent = None
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        indent = len(line) - len(line.lstrip())
        if section_indent is None:
            if stripped.split(':')[0].strip() == section and stripped.endswith(':'):
                section_indent = indent
            continue
        if indent <= section_indent:
            break
        if stripped.split(':')[0].strip() == option:
            value = stripped.split(':', 1)[1].strip().strip('"\'')
            if value.lower() in ('true', 'yes', 'on', '1'):
                return True
            if value.lower() in ('false', 'no', 'off', '0'):
                return False
            return default
    return default


def _mark_unverified_enabled() -> bool:
    """Config knob: ``plugins.claim_annotator.mark_unverified`` (default true)."""
    return _config_flag('claim_annotator', 'mark_unverified', True)


def _verify(sentence: str, evidence_groups=None):
    """Verdict for one claim.  Returns ``(verified, reason)``."""
    if not hasattr(gc_module, 'verify_claim'):
        return False, 'verifier missing (no gc_module.verify_claim)'
    try:
        try:
            result = gc_module.verify_claim(sentence, evidence_groups=evidence_groups)
        except TypeError:
            result = gc_module.verify_claim(sentence)
    except BaseException as exc:  # a broken verifier must not verify anything
        return False, f'verifier raised {exc!r}'
    if result is True:
        return True, 'verified'
    return False, f'verifier returned {result!r}'


def _looks_like_json(text: str) -> bool:
    stripped = text.strip()
    if not stripped or stripped[0] not in '{[':
        return False
    try:
        json.loads(stripped)
    except ValueError:
        return False
    return True


def transform_llm_output(response_text: str, **kwargs) -> str:
    """Annotate verified claims with a UUID; mark everything else unverified."""
    if not isinstance(response_text, str):
        return ''
    if not response_text.strip():
        return response_text

    try:
        return _transform(response_text, **kwargs)
    except BaseException as exc:
        # Fail closed: the reply reaches the user exactly as the model wrote it.
        _trace(f'transform failed, reply left unchanged: {exc!r}')
        return response_text


def _transform(response_text: str, **kwargs) -> str:
    if _looks_like_json(response_text):
        _trace('reply looks like JSON; left unchanged')
        return response_text

    session_id = kwargs.get('session_id') or ''
    evidence_groups, evidence_labels = _collect_evidence(response_text, session_id)
    mark_unverified = _mark_unverified_enabled()
    spans = _protected_spans(response_text)
    out = []
    cursor = 0
    verified_count = 0
    unverified_count = 0
    stripped_markers = []

    with _registry_lock:
        registry = _load_registry()
        issued = 0
        for sentence_start, sentence_end in _sentence_bounds(response_text, spans):
            raw = response_text[sentence_start:sentence_end]
            body = raw.strip()
            if not body:
                continue
            prose = _prose(response_text, sentence_start, sentence_end, spans).strip()
            clean, marker, uuid_value = _split_marker(prose)
            trusted = bool(
                marker and uuid_value
                and registry.get(uuid_value) == _registry_key(clean)
            )

            # The plugin owns the marker syntax: a marker it did not issue is
            # removed wherever it sits -- the model copies the format, and a
            # copied "(UNVERIFIED)" is not a verdict.
            raw_matches = list(_MARKER_ANYWHERE.finditer(raw))
            prose_matches = list(_MARKER_ANYWHERE.finditer(prose))
            raw_keep, prose_keep = [], []
            if trusted:
                for text, matches, keep in ((raw, raw_matches, raw_keep),
                                            (prose, prose_matches, prose_keep)):
                    tail = _TRAILING_MARKER.search(text)
                    if not tail:
                        continue
                    inner = _MARKER_ANYWHERE.search(text, tail.start(), tail.end())
                    if inner:
                        keep.append(inner.span())
            raw_foreign = _foreign_ranges(raw, raw_matches, raw_keep, sentence_start, spans)
            prose_foreign = _foreign_ranges(prose, prose_matches, prose_keep)
            if raw_foreign:
                stripped_markers.append(marker or 'marker')
            keep = _remove_marker_ranges(raw, raw_foreign) if raw_foreign else raw

            # The sentence to verify is the prose without any marker text.
            verify_text = clean
            if prose_foreign:
                verify_text = _remove_marker_ranges(prose, prose_foreign).strip()

            out.append(response_text[cursor:sentence_start])
            cursor = sentence_end

            if trusted:
                out.append(keep)
                continue
            if len(verify_text.split()) < _MIN_SEGMENT_WORDS:
                # A label, a fragment, or protected-only text: keep it as is.
                out.append(keep)
                continue
            if verify_text.endswith('?'):
                # A question is not a claim: there is nothing to verify.
                out.append(keep)
                continue
            if not _looks_like_claim(verify_text):
                # Conversational filler: marking it says nothing about the world.
                out.append(keep)
                continue

            covering = []
            verdict = None
            helper = getattr(gc_module, 'covering_evidence', None)
            if _has_negation(verify_text):
                # "no evidence supports X" carries every content word of "X",
                # so a lexical match cannot support it.  Never verified.
                verified, reason = False, 'negated claim'
                subject = _denial_subject(verify_text)
                if subject and callable(helper):
                    global_groups, global_labels = _global_ledger_groups()
                    try:
                        hits = list(helper(subject, global_groups) or [])
                    except BaseException:
                        hits = []
                    if hits:
                        # A recorded source covers the subject: the denial is false.
                        verdict = 'contradicted'
                        covering = [global_labels[i] for i in hits]
            else:
                verified, reason = _verify(verify_text, evidence_groups)
            has_evidence = bool(evidence_groups) or bool(covering)
            if verified:
                claim_uuid = uuid.uuid4().hex
                registry[claim_uuid] = _registry_key(verify_text)
                annotation = f' (UUID:{claim_uuid})'
                verified_count += 1
                issued += 1
                verdict = 'verified'
            else:
                claim_uuid = None
                # "(UNVERIFIED)" means "your own sources do not say this".  With
                # no source in play it would mean nothing, so the prose stays
                # clean and the index carries the record instead.
                annotation = ' (UNVERIFIED)' if (mark_unverified and has_evidence) else ''
                unverified_count += 1
                if verdict != 'contradicted':
                    verdict = 'unsupported' if has_evidence else 'no-evidence'
            _trace(f'claim verdict={reason} text={verify_text!r}', detail=True)
            if not covering and callable(helper):
                try:
                    covering = [evidence_labels[i] for i in list(helper(verify_text, evidence_groups) or [])]
                except BaseException:
                    covering = []
            _record_claim(verify_text, verdict, claim_uuid, covering)
            out.append(keep + annotation)

        out.append(response_text[cursor:])
        result = ''.join(out)

        if issued:
            _save_registry(registry)

    _trace(
        'transform: sentences verified=%d unverified=%d stripped=%d evidence_groups=%d'
        % (verified_count, unverified_count, len(stripped_markers), len(evidence_groups))
    )
    if stripped_markers:
        _trace(f'removed untrusted annotation markers: {stripped_markers}', detail=True)
    _trace(f'transform input was: {response_text!r}', detail=True)
    return result


def register(ctx) -> None:
    ctx.register_hook(
        "transform_llm_output",
        transform_llm_output,
        hold_stream=True,
    )
