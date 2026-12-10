#!/bin/sh
# The one check. Run it before every commit; CI runs this same file.
set -eu
cd "$(dirname "$0")/.."
python="${PYTHON:-.venv/bin/python}"
"$python" -m ruff check .
"$python" -m pytest -q
sh scripts/check-js.sh
node house-site/dev/check.mjs
