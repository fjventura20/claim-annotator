# claim-annotator

Canonical source for the Hermes `claim-annotator` plugin: a
`transform_llm_output` hook that annotates each verified claim in a reply with
`(UUID:<32 hex>)`, and each uncovered claim with `(UNVERIFIED)`.

The plugin performs no retrieval of its own. It verifies a claim against the
sources the reply cites inline (the grounded-citations ledger) plus the
material this session already retrieved.

## Layout

```
plugin/__init__.py        the hook
plugin/plugin.yaml        plugin metadata
plugin/lib/sources.py     the evidence resolver (support matching, ledger I/O)
plugin/lib/_hermes_home.py  HERMES_HOME resolution without hermes_constants
tests/                    the test suites
```

## Install

The plugin is a normal Hermes plugin directory. Copy it into the active
profile's plugin directory:

```bash
./install.sh                      # into the default profile
./install.sh --profile executor  # into a named profile
```

The script refuses to overwrite an existing installation without
`--force`, and prints the SHA-256 of every file it writes.

Hermes holds a loaded plugin module in memory. After installing, reload the
plugin in the running gateway so it executes the new build:

```bash
hermes plugins disable claim-annotator
hermes plugins enable claim-annotator
```

## Restore

`./restore.sh` re-installs from this repository and re-verifies every file
against `MANIFEST.sha256`. To check an installation without touching the
active profile, restore into an isolated location:

```bash
./restore.sh --isolated /tmp/claim-annotator-check
```

That restores into the given directory, verifies the hashes, and runs the
test suites against the restored copy. It never writes to a Hermes profile.

## Tests

```bash
python3 tests/test_support_resolver.py   # the resolver's support matching
python3 tests/test_claim_annotator.py     # the hook's end-to-end behaviour
```

`test_support_resolver.py` is the regression suite for the false-verification
defect: word overlap is not support. It must reject a claim whose subject and
object are swapped, whose number, date, or entity differs from the evidence,
whose polarity is negated, or which adds an assertion the evidence does not
make — while positive controls still receive a UUID.

## Why the source lives here

The plugin used to exist only as an untracked directory inside the Hermes
source checkout, where `hermes update` could delete it without warning. It now
lives in version control, with a manifest of hashes and a restore path.
