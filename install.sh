#!/usr/bin/env bash
# Install the claim-annotator plugin into a Hermes profile.
#
# The plugin directory is copied verbatim, so the installed bytes are the
# committed bytes. Every written file's SHA-256 is printed.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROFILE=""
FORCE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile) PROFILE="$2"; shift 2 ;;
    --force)   FORCE=1; shift ;;
    -h|--help) sed -n '2,8p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [[ -n "$PROFILE" ]]; then
  HERMES_HOME_DIR="${HOME}/.hermes/profiles/${PROFILE}"
else
  HERMES_HOME_DIR="${HOME}/.hermes"
fi
TARGET="${HERMES_HOME_DIR}/plugins/claim-annotator"

if [[ -e "$TARGET" && "$FORCE" -ne 1 ]]; then
  echo "refusing to overwrite ${TARGET} (use --force)" >&2
  exit 1
fi

mkdir -p "$TARGET"
rm -rf "${TARGET:?}/lib"
cp -R "${REPO_DIR}/plugin/." "$TARGET/"

echo "installed to ${TARGET}"
echo "--- SHA-256 ---"
find "$TARGET" -type f -name '*.py' -o -type f -name '*.yaml' | sort | while read -r f; do
  printf '%s  %s\n' "$(sha256sum "$f" | cut -d' ' -f1)" "${f#"$TARGET"/}"
done
