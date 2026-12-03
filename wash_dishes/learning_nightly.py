"""Nightly CLI entry point. Never stops/restarts camera services to fit a model."""
import os
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from .learning_jobs import run


def camera_active():
    # Fail closed on unknown service state. Training cannot fit alongside loaded live models.
    if sys.platform != 'linux':
        return False
    from .scheduled import ANALYSIS
    result = subprocess.run(['systemctl', '--user', 'show', '--property=ActiveState', '--value', ANALYSIS],
                            capture_output=True, text=True)
    return result.returncode != 0 or result.stdout.strip() not in ('inactive', 'failed')


def nightly(store, *, now=None):
    now = now or datetime.now(ZoneInfo(os.getenv('WASHDISHES_TIMEZONE', 'America/Los_Angeles')))
    if now.hour != 4 or now.minute < 45:
        return {'status': 'outside_quiet_hour', 'reason': 'Runs between 4:45 and 5 AM Pacific.'}
    os.nice(10)
    from .learning_state import camera_busy
    from .service_runtime import analysis_lease

    day = now.date().isoformat()
    if camera_active():
        return run(store, busy=lambda: camera_busy(store.root, active=camera_active()), day=day, allow_detector=False)
    with analysis_lease(store.root) as acquired:
        return run(store, busy=lambda: not acquired or camera_active(), day=day, allow_detector=acquired)
