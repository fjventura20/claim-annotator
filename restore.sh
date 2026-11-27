#!/usr/bin/env bash
# Restore the claim-annotator plugin and verify it.
#
#   ./restore.sh                      restore into the default profile
#   ./restore.sh --profile executor   restore into a named profile
#   ./restore.sh --isolated DIR       restore into DIR and verify, touching
#                                     no Hermes profile
#
# The restored copy is checked against MANIFEST.sha256 before it is used.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROFILE=""
ISOLATED=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile) PROFILE="$2"; shift 2 ;;
    --isolated) ISOLATED="$2"; shift 2 ;;
    -h|--help) sed -n '2,10p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

MANIFEST="${REPO_DIR}/MANIFEST.sha256"
REPO_MANIFEST="${REPO_DIR}/MANIFEST.repo.sha256"

echo "== verifying the source tree against MANIFEST.repo.sha256 =="
if [[ ! -f "$REPO_MANIFEST" ]]; then
  echo "MANIFEST.repo.sha256 is missing; cannot verify" >&2
  exit 1
fi
( cd "$REPO_DIR" && sha256sum --check --quiet MANIFEST.repo.sha256 ) \
  && echo "source tree verified" \
  || { echo "source tree does not match MANIFEST.repo.sha256" >&2; exit 1; }

if [[ -n "$ISOLATED" ]]; then
  # Reproduce the repository layout so MANIFEST.sha256 (which names
  # plugin/... paths) verifies against the restored copy.
  TARGET="$ISOLATED"
  mkdir -p "$TARGET"
  rm -rf "${TARGET:?}/plugin" "${TARGET:?}/lib"
  cp -R "${REPO_DIR}/plugin" "$TARGET/plugin"
else
  if [[ -n "$PROFILE" ]]; then
    HERMES_HOME_DIR="${HOME}/.hermes/profiles/${PROFILE}"
  else
    HERMES_HOME_DIR="${HOME}/.hermes"
  fi
  TARGET="${HERMES_HOME_DIR}/plugins/claim-annotator"
  "${REPO_DIR}/install.sh" ${PROFILE:+--profile "$PROFILE"} --force >/dev/null
fi

echo "== verifying the restored copy against MANIFEST.sha256 =="
( cd "$TARGET" && sha256sum --check --quiet "$MANIFEST" ) \
  && echo "restored copy verified" \
  || { echo "restored copy does not match MANIFEST.sha256" >&2; exit 1; }

echo "== running the test suites against the restored copy =="
PYTHON="${PYTHON:-python3}"
RESOLVER_TEST="$REPO_DIR/tests/test_support_resolver.py"
if [[ -n "$ISOLATED" ]]; then
  # Point the resolver suite at the restored copy rather than the source tree.
  TMP_TEST="$(mktemp -t resolver-XXXX.py)"
  sed "s|REPO = pathlib.Path(__file__).resolve().parent.parent|REPO = pathlib.Path('${TARGET}').resolve()|" \
      "$RESOLVER_TEST" > "$TMP_TEST"
  "$PYTHON" "$TMP_TEST"
  rm -f "$TMP_TEST"
else
  "$PYTHON" "$RESOLVER_TEST"
fi

echo "restoration complete: ${TARGET}"
