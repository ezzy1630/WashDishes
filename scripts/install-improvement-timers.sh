#!/usr/bin/env bash
set -euo pipefail
exec "$(dirname -- "$0")/install-jetson-service.sh" "$@"
