#!/bin/sh
# These are browser ES modules. Force module parsing; Node's automatic .js
# detection can skip a syntax failure that --input-type=module catches.
set -eu
cd "$(dirname "$0")/.."
count=0
for path in $(git ls-files 'wash_dishes/static/*.js' 'house-site/js/*.js'); do
  node --input-type=module --check < "$path"
  count=$((count + 1))
done
# An empty list means the paths moved, not that every file parsed.
[ "$count" -gt 20 ] || { echo "Only $count browser modules found; fix the paths in scripts/check-js.sh." >&2; exit 1; }
node --test tests/*.mjs
