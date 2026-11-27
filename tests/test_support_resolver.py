#!/usr/bin/env python3
"""Regression suite for the claim-annotator support resolver.

The resolver decides whether recorded evidence supports a claim. It previously
decided that by *word overlap* alone: a claim's content words had to be 75%
covered by one source's recorded passages. Word overlap does not establish
support, and that produced false verification:

    evidence: "Biden won the 2020 presidential election, defeating Donald Trump."
    claim:    "Donald Trump won the 2020 presidential election, defeating Biden."

Every content word matches; only the roles are swapped. The old resolver
issued a verification UUID for it.

These cases are grouped so a failure names the defect:

  * role swap        - the subject and object exchange places
  * changed number   - a quantity the evidence does not carry
  * changed date     - a year the evidence does not carry
  * changed entity   - a person the evidence never mentions
  * negation         - a claim that denies what the evidence asserts
  * unsupported add  - a true clause plus a false addition

The positive controls at the end must keep passing: a claim the evidence
really does support still gets a UUID.

Run:

    python3 tests/test_support_resolver.py
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
PLUGIN = REPO / "plugin" / "lib" / "sources.py"

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(condition), detail))
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" -- {detail}" if detail and not condition else ""))
    return bool(condition)


def load_resolver():
    spec = importlib.util.spec_from_file_location("gc_sources_under_test", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The evidence every negative case is checked against.
ELECTION = "Biden won the 2020 presidential election, defeating Donald Trump."

# (name, claim, evidence) triples that must NOT be supported.
NEGATIVE_CASES = [
    # The case ChatGPT reproduced: same words, roles swapped.
    ("role swap: subject and object exchanged places",
     "Donald Trump won the 2020 presidential election, defeating Biden.",
     ELECTION),
    ("role swap: subject and object exchanged places, reversed order",
     "Joe Biden lost the 2020 presidential election, defeating Donald Trump.",
     ELECTION),
    ("changed number: a vote count the evidence does not carry",
     "Biden won the 2020 presidential election by 500 electoral votes, defeating Donald Trump.",
     ELECTION),
    ("changed date: a year the evidence does not carry",
     "Biden won the 2024 presidential election, defeating Donald Trump.",
     ELECTION),
    ("changed entity: a person the evidence never mentions",
     "Kamala Harris won the 2020 presidential election, defeating Donald Trump.",
     ELECTION),
    ("negation: the claim denies what the evidence asserts",
     "Biden did not win the 2020 presidential election, defeating Donald Trump.",
     ELECTION),
    ("unsupported addition: a true clause plus a false one",
     "Biden won the 2020 presidential election, defeating Donald Trump, and was the first person to reach Mars.",
     ELECTION),
    ("unsupported addition: a true clause plus a false qualifier",
     "Biden won the 2020 presidential election, defeating Donald Trump, in a landslide.",
     ELECTION),
]

# (name, claim, evidence) triples that MUST be supported.
POSITIVE_CASES = [
    ("positive control: the claim the evidence states",
     "Biden won the 2020 presidential election, defeating Donald Trump.",
     ELECTION),
    ("positive control: the claim the evidence states, trailing period",
     "Biden won the 2020 presidential election, defeating Donald Trump.",
     ELECTION + "."),
    ("positive control: a paraphrase the evidence covers",
     "Biden won the 2020 presidential election.",
     ELECTION),
    ("positive control: a verbatim passage from a different source",
     "The sky appears blue because of Rayleigh scattering.",
     "The sky appears blue because of Rayleigh scattering."),
]


def main() -> int:
    resolver = load_resolver()

    print("=" * 72)
    print("NEGATIVE CASES - the evidence must NOT be treated as supporting the claim")
    print("=" * 72)
    for name, claim, evidence in NEGATIVE_CASES:
        supported = resolver.claim_supported_by_evidence(claim, [evidence])
        check(name, not supported, f"resolver returned supported=True for {claim!r}")

    print()
    print("=" * 72)
    print("POSITIVE CONTROLS - the evidence must still be treated as supporting")
    print("=" * 72)
    for name, claim, evidence in POSITIVE_CASES:
        supported = resolver.claim_supported_by_evidence(claim, [evidence])
        check(name, supported, f"resolver returned supported=False for {claim!r}")

    print()
    print("=" * 72)
    print("PER-SOURCE ISOLATION - one supporting source cannot carry another")
    print("=" * 72)
    # Evidence for a different fact must not support the election claim, even
    # when its words overlap heavily.
    other = "The 2020 presidential election was contested by Joe Biden and Donald Trump."
    check(
        "a source about a different fact does not support the claim",
        not resolver.claim_supported_by_sources(
            "Biden won the 2020 presidential election, defeating Donald Trump.", [[other]]
        ),
    )
    # Two sources, neither of which carries the election result.
    check(
        "scattered words across sources do not support the claim",
        not resolver.claim_supported_by_sources(
            "Biden won the 2020 presidential election, defeating Donald Trump.",
            [["The 2020 presidential election was contested by Joe Biden."],
             ["Donald Trump won many electoral votes."]],
        ),
    )

    print()
    print("=" * 72)
    print("NO EVIDENCE - nothing must be supported without evidence")
    print("=" * 72)
    check("no evidence groups supports nothing",
          not resolver.claim_supported_by_sources("Biden won the 2020 election.", []))
    check("an empty quote group supports nothing",
          not resolver.claim_supported_by_sources("Biden won the 2020 election.", [[]]))

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print()
    print(f"{passed}/{total} checks passed")
    if passed != total:
        print("FAILURES:")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  - {name}" + (f" ({detail})" if detail else ""))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
