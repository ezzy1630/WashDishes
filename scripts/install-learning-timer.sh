#!/usr/bin/env bash
# The learning schedule is installed with the API, recorder and analysis services.
set -euo pipefail
exec "$(dirname -- "$0")/install-jetson-service.sh" "$@"
