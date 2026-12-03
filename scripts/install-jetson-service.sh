#!/usr/bin/env bash
# On a clean host, install the household services and default timers.
# TRUTH_JSON FOOTAGE_DIR pairs enable weekly detector retraining. --disable-improve turns it off.
set -euo pipefail
[[ "$(uname -s)" == Linux ]] || { echo 'Install on the Jetson Linux host.' >&2; exit 1; }
repo="$(cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$repo"
python="$repo/.venv/bin/python"
[[ -x "$python" ]] || { echo 'Prepare the virtual environment on the Jetson first.' >&2; exit 1; }
base="$(realpath -m "${WASHDISHES_DATA_DIR:-$HOME/.local/share/washdishes}")"
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
stage="$(mktemp -d)"
trap 'rm -rf -- "$stage"' EXIT
"$python" -m wash_dishes.jetson_units --previous-policy "$base/live/scheduled-jobs/installed.json" "$repo" "$base" "$stage" "$@"
systemd-analyze --user verify "$stage"/*.service "$stage"/*.timer
# Stop legacy maintenance before switching its target from the API to analysis.
for job in proof-review verifier improve identity learning; do
  for type in timer service; do
    unit="dish-watch-$job.$type"
    if [[ "$(systemctl --user show -p LoadState --value "$unit")" == loaded ]]; then
      systemctl --user stop "$unit"
    fi
  done
done
mkdir -p "$units"
install -m 0644 "$stage"/*.service "$stage"/*.timer "$units"
systemctl --user daemon-reload
# Only the original combined unit owns the relay ports. Stop it before the first recorder start.
systemctl --user stop dish-watch-analysis.service dish-watch.service
systemctl --user enable --now dish-watch-recorder.service dish-watch.service dish-watch-analysis.service
systemctl --user disable --now dish-watch-verifier.timer
if "$python" -c 'import json, sys; sys.exit(not json.load(sys.stdin)["enabled"]["improve"])' < "$stage/installed.json"; then
  systemctl --user enable --now dish-watch-improve.timer
else
  systemctl --user disable --now dish-watch-improve.timer
fi
systemctl --user enable --now dish-watch-identity.timer dish-watch-learning.timer dish-watch-proof-review.timer
for job in identity learning proof-review; do
  systemctl --user is-enabled --quiet "dish-watch-$job.timer"
  systemctl --user is-active --quiet "dish-watch-$job.timer"
done
ready=false
for attempt in {1..30}; do
  if curl -fsS http://127.0.0.1:8787/api/health >/dev/null 2>&1 && systemctl --user is-active --quiet dish-watch-analysis.service; then
    ready=true
    break
  fi
  sleep 1
done
[[ "$ready" == true ]] || { echo 'Dish Watch API or analysis did not start. Inspect the user services.' >&2; exit 1; }
install -d -m 0700 "$base/live/scheduled-jobs"
install -m 0600 "$stage/installed.json" "$base/live/scheduled-jobs/installed.json"
manifest_args=(--units "$units")
if [[ -n "${WASHDISHES_FRONTEND_REVISION:-}" ]]; then
  manifest_args+=(--frontend-revision "$WASHDISHES_FRONTEND_REVISION")
fi
WASHDISHES_DATA_DIR="$base" "$python" -m wash_dishes installation-manifest "${manifest_args[@]}"
systemctl --user list-timers 'dish-watch-*'
echo 'Dish Watch services are running. User lingering is required to start without a login.'
