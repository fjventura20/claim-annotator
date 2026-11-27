#!/usr/bin/env python3
"""Deterministic acceptance tests for the claim-annotator plugin.

Run:  python3 test_claim_annotator.py

The plugin is exercised in-process with HERMES_HOME pointed at a throwaway
directory, so the real ledger, the real state DB and the real annotation
registry are untouched.

Policy under test (v3):

* evidence in play    -> covered claim: one UUID; uncovered claim: (UNVERIFIED)
* no evidence in play -> the reply is left exactly as the model wrote it
* a question is not a claim
* a marker the plugin did not issue is removed and the claim re-decided
"""

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent / 'plugin' / '__init__.py'

RESULTS = []


def check(name, condition, detail=''):
    RESULTS.append((name, bool(condition), detail))
    status = 'PASS' if condition else 'FAIL'
    print(f'[{status}] {name}' + (f' -- {detail}' if detail and not condition else ''))
    return bool(condition)


def load_plugin(home):
    os.environ['HERMES_HOME'] = str(home)
    spec = importlib.util.spec_from_file_location('claim_annotator_under_test', PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def annotations(text):
    return re.findall(r'\s*\((?:UUID:[0-9a-f]{32}|UNVERIFIED)\)', text)


def strip_annotations(text):
    return re.sub(r'\s*\((?:UUID:[0-9a-f]{32}|UNVERIFIED)\)', '', text)


def uuid_markers(text):
    return re.findall(r'\(UUID:([0-9a-f]{32})\)', text)


def write_ledger(home, entries):
    ledger = home / 'cache' / 'citations' / 'ledger.json'
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({'version': 1, 'sources': entries}), encoding='utf-8')
    # resolve_ledger_path() prefers this env var, so the verifier reads the
    # test ledger instead of the real one.
    os.environ['HERMES_CITATION_LEDGER'] = str(ledger)


def write_session_tool_rows(home, session_id, tool_name, content):
    """A state DB with one tool result, as the runtime would have stored it."""
    db = home / 'state.db'
    connection = sqlite3.connect(db)
    connection.execute(
        'CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, '
        'session_id TEXT, role TEXT, content TEXT, tool_name TEXT)'
    )
    connection.execute(
        'INSERT INTO messages (session_id, role, content, tool_name) VALUES (?,?,?,?)',
        (session_id, 'tool', content, tool_name),
    )
    connection.commit()
    connection.close()


def set_evidence(plugin, groups):
    """Force the session material the plugin sees (the ledger stays real)."""
    plugin.collect_session_evidence = lambda session_id: list(groups)


def main():
    home = Path(tempfile.mkdtemp(prefix='claim-annotator-test-'))
    try:
        plugin = load_plugin(home)
        transform = plugin.transform_llm_output
        original_session_collector = plugin.collect_session_evidence
        write_ledger(home, [])

        # --- No evidence in play: the plugin says nothing ---------------------
        set_evidence(plugin, [])
        untouched = ('Joe Biden won the 2020 U.S. presidential election. '
                     'There are exactly 17 intelligent civilizations beyond the observable universe.')
        out = transform(untouched)
        check('no evidence -> reply untouched', out == untouched, out)

        # Evidence that covers a general claim.
        evidence = [[
            'The Democratic ticket of former vice president Joe Biden defeated the incumbent '
            'Republican President Donald Trump in the 2020 presidential election.'
        ]]
        set_evidence(plugin, evidence)

        # --- Fixture A: two plain sentences, two annotations -----------------
        out = transform('Venus is the second planet from the Sun. Mars is the fourth planet from the Sun.')
        check('A: two annotations', len(annotations(out)) == 2, out)
        check('A: roundtrip exact',
              strip_annotations(out) == 'Venus is the second planet from the Sun. Mars is the fourth planet from the Sun.', out)

        # --- Fixture B: abbreviations and decimals ---------------------------
        out = transform('Dr. Smith measured 3.14 inches.')
        check('B: one annotation', len(annotations(out)) == 1, out)
        check('B: no split at Dr.', 'Dr. Smith' in out, out)
        check('B: decimal intact', '3.14' in out, out)
        check('B: roundtrip exact', strip_annotations(out) == 'Dr. Smith measured 3.14 inches.', out)

        # --- Fixture C1: whitespace preserved ---------------------------------
        src = 'Items:\n- First item.\n- Second item.\n\nA new paragraph follows.\n'
        out = transform(src)
        check('C1: roundtrip exact', strip_annotations(out) == src, repr(out))
        check('C1: whitespace preserved', out.count('\n') == src.count('\n'), repr(out))

        # --- Fixture C2: fenced code preserved --------------------------------
        src = 'Example:\n```python\nvalue = 3.14\nprint("Dr. Smith.", value)\n```\n\nThe example prints a value.\n'
        out = transform(src)
        check('C2: fence preserved', '```python\nvalue = 3.14\nprint("Dr. Smith.", value)\n```' in out, repr(out))
        check('C2: roundtrip exact', strip_annotations(out) == src, repr(out))

        # --- Fixture C3: inline code, link and table preserved ---------------
        src = ('Use `print("Hello.")` with [the reference](https://example.invalid/v1.2?q=3.14).\n\n'
               '| Name | Value |\n| --- | --- |\n| Dr. Smith | 3.14 |\n')
        out = transform(src)
        for piece in ('`print("Hello.")`',
                      '[the reference](https://example.invalid/v1.2?q=3.14)',
                      '| Name | Value |\n| --- | --- |\n| Dr. Smith | 3.14 |'):
            check(f'C3: preserved {piece[:24]!r}', piece in out, repr(out))
        check('C3: roundtrip exact', strip_annotations(out) == src, repr(out))

        # --- Fixture C4: fenced block only, unchanged ------------------------
        src = '~~~python\nprint("A sentence. Another sentence.")\n~~~\n'
        out = transform(src)
        check('C4: unchanged', out == src, repr(out))

        # --- Fixture D: empty input ------------------------------------------
        check('D1: empty unchanged', transform('') == '', repr(transform('')))
        check('D2: blank unchanged', transform(' \n\t\n') == ' \n\t\n', repr(transform(' \n\t\n')))

        # --- Fixture E: transform twice, same ids, no duplicates -------------
        first = transform('Venus is the second planet from the Sun. Mars is the fourth planet from the Sun.')
        second = transform(first)
        check('E: second pass identical', first == second, f'{first!r} != {second!r}')
        check('E: one annotation per sentence', len(annotations(first)) == 2, first)

        # --- Fixture F: an internal failure leaves the reply untouched --------
        original_transform = plugin._verify
        plugin._verify = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom'))
        try:
            src = 'Keep this response intact.'
            out = transform(src)
            check('F: reply unchanged on internal failure', out == src, repr(out))
        finally:
            plugin._verify = original_transform

        # --- Verifier raising: claim is UNVERIFIED, no UUID -------------------
        original_verifier = plugin.gc_module.verify_claim
        plugin.gc_module.verify_claim = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('verifier down'))
        try:
            out = transform('The Apollo program landed 12 people on the Moon.')
            check('verifier error -> UNVERIFIED', '(UNVERIFIED)' in out and not uuid_markers(out), out)
        finally:
            plugin.gc_module.verify_claim = original_verifier

        # --- Missing verifier: UNVERIFIED, no UUID -----------------------------
        del plugin.gc_module.verify_claim
        try:
            out = transform('The Apollo program landed 12 people on the Moon.')
            check('missing verifier -> UNVERIFIED', '(UNVERIFIED)' in out and not uuid_markers(out), out)
        finally:
            plugin.gc_module.verify_claim = original_verifier

        # --- THE LIVE FAILURE: model-invented UUID on an unsupported claim ----
        live = ('There are exactly 17 intelligent civilizations beyond the observable universe. '
                '(UUID:b1faaaa2640e046afa23dffb43cca5f76)')
        out = transform(live)
        check('live: model-invented UUID removed', 'b1faaaa2640e046afa23dffb43cca5f76' not in out, out)
        check('live: no UUID at all', not uuid_markers(out), out)
        check('live: marked UNVERIFIED', out.strip().endswith('(UNVERIFIED)'), out)
        check('live: claim text intact', out.startswith('There are exactly 17 intelligent civilizations beyond the observable universe.'), out)

        # A UUID the plugin issued for a DIFFERENT claim is not trusted either.
        plugin._save_registry({'b1faaaa2640e046afa23dffb43cca5f76': 'joe biden won the 2020 u.s. presidential election'})
        out = transform(live)
        check('live: echoed UUID of another claim removed', 'b1faaaa2640e046afa23dffb43cca5f76' not in out, out)

        # --- Evidence in the ledger: a verified claim gets exactly one UUID ----
        write_ledger(home, [{
            'id': 1,
            'url': 'https://example.invalid/2020-election',
            'title': '2020 election result',
            'accessed': '2026-11-24',
            'quotes': [{'text': 'Biden won the 2020 presidential election, defeating Donald Trump',
                        'added': '2026-11-24'}],
        }])
        set_evidence(plugin, [])
        # A ledger source counts only when the reply cites it.
        issued = transform('Biden won the 2020 presidential election, defeating Donald Trump. [1]')
        check('cited ledger source verifies the claim', len(uuid_markers(issued)) == 1, issued)
        check('verified: no UNVERIFIED marker', '(UNVERIFIED)' not in issued, issued)
        out2 = transform(issued)
        check('verified: idempotent', out2 == issued, f'{issued!r} != {out2!r}')

        # Uncited ledger source: no evidence in play for this reply.
        out = transform('Biden won the 2020 presidential election, defeating Donald Trump.')
        check('uncited ledger source is not evidence', not uuid_markers(out) and '(UNVERIFIED)' not in out, out)

        # Cited, but the source does not say this -> "citation needed".
        original_read = plugin._mark_unverified_enabled
        plugin._mark_unverified_enabled = lambda: True
        try:
            out = transform('There are exactly 17 intelligent civilizations beyond the observable universe. [1]')
            check('cited but uncovered -> UNVERIFIED', '(UNVERIFIED)' in out and not uuid_markers(out), out)
        finally:
            plugin._mark_unverified_enabled = original_read

        # --- Session tool material is evidence --------------------------------
        write_ledger(home, [])  # the ledger is empty; only the session material is left
        real_session_collector = original_session_collector
        plugin.collect_session_evidence = real_session_collector
        write_session_tool_rows(
            home, 'sess-1', 'web_search',
            '<untrusted_tool_result source="web_search">\n'
            '{"data": {"web": [{"title": "2020 election", "description": '
            '"Joe Biden won the 2020 United States presidential election, defeating Donald Trump, '
            'with 306 electoral votes."}]}}\n</untrusted_tool_result>')
        out = transform('Joe Biden won the 2020 United States presidential election, defeating Donald Trump, '
                        'with 306 electoral votes.', session_id='sess-1')
        check('session evidence: verified claim gets a UUID', len(uuid_markers(out)) == 1, out)
        out = transform('There are exactly 17 intelligent civilizations beyond the observable universe.',
                        session_id='sess-1')
        check('session evidence: unsupported claim unverified', '(UNVERIFIED)' in out and not uuid_markers(out), out)

        # --- Conversational filler is not a claim -----------------------------
        set_evidence(plugin, evidence)
        filler = 'Let me know if you want more detail on any of this.'
        out = transform(filler)
        check('filler not marked', out == filler, out)

        # --- Bold markers must not hide a sentence end ------------------------
        set_evidence(plugin, evidence)
        out = transform('**Venus is the second planet from the Sun.**\n\n**Mars is the fourth planet from the Sun.**')
        check('bold: two annotations', len(annotations(out)) == 2, repr(out))

        # --- A model-written marker anywhere is removed ------------------------
        set_evidence(plugin, evidence)
        original_read = plugin._mark_unverified_enabled
        plugin._mark_unverified_enabled = lambda: False
        try:
            out = transform('(UNVERIFIED) — No empirical evidence can verify civilizations '
                            'beyond the observable universe, and no method can count them.')
            check('leading model marker removed', '(UNVERIFIED)' not in out, repr(out))
            check('leading model marker: text kept',
                  'No empirical evidence can verify civilizations' in out, repr(out))
        finally:
            plugin._mark_unverified_enabled = original_read
        original_read = plugin._mark_unverified_enabled
        plugin._mark_unverified_enabled = lambda: False
        try:
            out = transform('Verified: atmospheric Rayleigh scattering makes the sky blue '
                            'during daytime. (UNVERIFIED)')
            check('trailing model marker removed', '(UNVERIFIED)' not in out, repr(out))
            check('trailing model marker: text kept', 'daytime.' in out, repr(out))
        finally:
            plugin._mark_unverified_enabled = original_read
        out = transform('The 2020 election went to Joe Biden (UUID:deadbeefdeadbeefdeadbeefdeadbeef).')
        check('mid-text model UUID removed', 'deadbeef' not in out, repr(out))
        out = transform('**(UNVERIFIED)** — No empirical evidence can verify that claim.')
        check('emphasis wrapper removed with the marker', '****' not in out, repr(out))
        check('emphasis wrapper: text kept', 'No empirical evidence' in out, repr(out))

        # --- Questions are not claims ------------------------------------------
        set_evidence(plugin, evidence)
        out = transform('Who won the 2020 presidential election?')
        check('question not marked', out == 'Who won the 2020 presidential election?', out)

        # --- mark_unverified = false: only UUIDs -------------------------------
        set_evidence(plugin, evidence)
        original_read = plugin._mark_unverified_enabled
        plugin._mark_unverified_enabled = lambda: False
        try:
            out = transform('There are exactly 17 intelligent civilizations beyond the observable universe.')
            check('mark_unverified=false: no marker', '(UNVERIFIED)' not in out and not uuid_markers(out), out)
        finally:
            plugin._mark_unverified_enabled = original_read

        # --- A negated claim is never verified -------------------------------
        set_evidence(plugin, [[
            'Joe Biden won the 2020 United States presidential election, defeating Donald Trump, '
            'with 306 electoral votes to Trump 232.']])
        out = transform('No evidence supports Joe Biden winning the 2020 U.S. presidential election.')
        check('negated claim gets no UUID', not uuid_markers(out), repr(out))
        records = [json.loads(l) for l in plugin.CLAIMS_LOG.read_text().splitlines() if l.strip()]
        last = records[-1]
        check('negated claim recorded as unsupported/contradicted',
              last['verdict'] in ('unsupported', 'contradicted'), str(last))

        # --- A marker inside inline code is protected -------------------------
        set_evidence(plugin, evidence)
        original_read = plugin._mark_unverified_enabled
        plugin._mark_unverified_enabled = lambda: False
        try:
            out = transform('The plugin writes `(UNVERIFIED)` when a claim has no backing.')
            check('inline-code marker preserved', '(UNVERIFIED)' in out, repr(out))
        finally:
            plugin._mark_unverified_enabled = original_read

        # --- The claims index records every judged claim ----------------------
        index = plugin.CLAIMS_LOG
        records = [json.loads(line) for line in index.read_text().splitlines() if line.strip()]
        verdicts = {r['verdict'] for r in records}
        check('index: records written', len(records) > 0, str(len(records)))
        check('index: verdicts recorded', 'verified' in verdicts, str(verdicts))
        check('index: unbacked claims recorded',
              'no-evidence' in verdicts or 'unsupported' in verdicts, str(verdicts))
        verified_rows = [r for r in records if r['verdict'] == 'verified']
        check('index: verified rows carry a uuid',
              all(r['uuid'] for r in verified_rows), str(verified_rows[:2]))
        check('index: verified rows name the evidence',
              any(r['evidence'] for r in verified_rows), str(verified_rows[:2]))

        # --- Fixture G: 100KB of prose ---------------------------------------
        set_evidence(plugin, evidence)
        big = ('A bounded example sentence. ' * 3000)
        start = time.time()
        out = transform(big)
        elapsed = time.time() - start
        check('G: no truncation', strip_annotations(out) == big, f'len {len(out)} vs {len(big)}')
        check('G: under 2 seconds', elapsed < 2.0, f'{elapsed:.2f}s')

        # --- JSON reply is left alone -----------------------------------------
        payload = '{"answer": "There are 17 civilizations."}'
        check('JSON reply unchanged', transform(payload) == payload, transform(payload))
    finally:
        shutil.rmtree(home, ignore_errors=True)

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f'\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed')
    if failed:
        print('FAILED:')
        for name in failed:
            print('  -', name)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())