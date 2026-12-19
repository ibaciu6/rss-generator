#!/usr/bin/env bash
# Regenerate the hashed lockfiles from the .in inputs.
#
# uv resolves for Python 3.11.5 (CI/Docker truth is latest 3.11;
# 3.11.5 is the floor soupsieve 4 requires) regardless of the interpreter running this script,
# and --generate-hashes makes pip refuse any artifact whose bytes do
# not match the lock. Run after editing requirements*.in, or to take
# in-range updates deliberately; commit .in and .txt together.
set -euo pipefail
cd "$(dirname "$0")/.."

UV="${UV:-uv}"
command -v "$UV" >/dev/null || {
  echo "uv not found: pip install uv (or set UV=/path/to/uv)" >&2
  exit 1
}

compile() {
  "$UV" pip compile "$1" \
    --python-version 3.11.5 \
    --generate-hashes \
    --output-file "$2"
}

compile requirements.in requirements-runtime.txt
compile requirements-lint.in requirements-lint.txt
compile requirements-dev.in requirements.txt
