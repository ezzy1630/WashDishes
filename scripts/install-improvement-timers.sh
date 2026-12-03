#!/usr/bin/env bash
# Optional truth/footage pairs enable weekly retraining at the unified installer.
set -euo pipefail
exec "$(dirname -- "$0")/install-jetson-service.sh" "$@"
