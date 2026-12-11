from __future__ import annotations

import json
import signal
import subprocess
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .media import atomic_write
from .service_runtime import analysis_lease
from .store import Store, stamp

ANALYSIS = 'dish-watch-analysis.service'
TIMEZONE = 'America/Los_Angeles'
OVERNIGHT = range(2, 6)
JOBS = {
    'identity': ('fit-identity', 'Daily person matching', '*-*-* 04:30', True),
    'learning': ('learn-nightly', 'Resident feedback learning', '*-*-* 04:45', True),
    'proof-review': ('review-proofs', 'Held proof review', '*-*-* *:05:00', True),
    'improve': ('improve', 'Weekly detector retraining', 'Sun *-*-* 02:00', False),
    'verifier': ('train-verifier', 'Legacy dish check trainer', '*-*-* 04:45', False),
}
DISABLED = {
    'improve': 'Requires an operator-approved set of recorded evaluation windows.',
    'verifier': 'The resident feedback job owns scheduled dish check fitting.',
}


def receipt_path(root, job):
    return root / 'scheduled-jobs' / f'{job}.json'


def _read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def overview(root):
    policy = _read_json(root / 'scheduled-jobs' / 'installed.json', None)
    return [{'id': job, 'name': name, 'schedule': calendar, 'timezone': TIMEZONE,
             'enabled': policy['enabled'].get(job, False) if policy else None,
             'disabled_reason': DISABLED.get(job),
             'last': _read_json(receipt_path(root, job), None)}
            for job, (_, name, calendar, _) in JOBS.items()]


def systemctl(*args):
    return subprocess.run(['systemctl', '--user', *args], capture_output=True, text=True, check=False)


def _change_analysis(action):
    result = systemctl(action, ANALYSIS)
    if result.returncode:
        raise RuntimeError(f'Analysis service could not {action}. See the systemd journal.')


def _resume_marker(root, job):
    return root / 'scheduled-jobs' / f'.{job}-resume-analysis'


@contextmanager
def paused_analysis(root, job):
    marker = _resume_marker(root, job)
    result = systemctl('show', '--property=ActiveState', '--value', ANALYSIS)
    state = result.stdout.strip()
    if result.returncode or state not in ('active', 'inactive', 'failed'):
        raise RuntimeError('Analysis service state is unknown or changing. No service was stopped.')
    try:
        if state == 'active':
            atomic_write(marker, b'Resume the analysis worker after maintenance.\n')
            _change_analysis('stop')
        with analysis_lease(root) as acquired:
            if not acquired:
                raise RuntimeError('Analysis or another maintenance run still has the model lease.')
            yield
    finally:
        if marker.exists():
            _change_analysis('start')
            marker.unlink()


def interrupted(root, job):
    marker = _resume_marker(root, job)
    if marker.exists():
        _change_analysis('start')
        marker.unlink()
    path = receipt_path(root, job)
    receipt = _read_json(path, {})
    if receipt.get('status') == 'running':
        atomic_write(path, json.dumps(receipt | {'status': 'interrupted', 'finished_at': stamp(),
                     'reason': 'The scheduled service ended before writing a result.'}).encode())


def proof_pending(root, *, motion=False):
    store = Store(root)
    try:
        with store.lock:
            exists = store.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='proofs'").fetchone()
            if not exists:
                return 0
            count = store.conn.execute("SELECT count(*) FROM proofs WHERE status='review'").fetchone()[0]
            if motion:
                from .proof_motion import pending_motion
                count += len(pending_motion(store))
            return count
    finally:
        store.close()


def observation_queue(store):
    from .proof_transfer import pending_transfers
    from .recordings import retained_segments
    from .store import utcnow

    segments = retained_segments(store.root / 'buffer')
    activity = []
    if segments and all((store.root / 'models' / name).is_file() for name in ('encoder6-fp32.onnx', 'three-head.npz')):
        from .proof_activity import pending_activity
        activity = pending_activity(store, utcnow(), segments)
    return pending_transfers(store, segments), activity


def run_scheduled(config, job, *, expected: Path, command_args, execute, now=None):
    database = config.existing_database(expected)
    with analysis_lease(config.root, f'.scheduled-{job}.lock') as acquired:
        if not acquired:
            return {'status': 'locked', 'reason': 'This scheduled job is already running.'}
        return _run_scheduled(config, job, database, command_args, execute, now)


def _run_scheduled(config, job, database, command_args, execute, now):
    command = JOBS[job][0]
    path = receipt_path(config.root, job)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    receipt = {'version': 1, 'job': job, 'status': 'running', 'started_at': stamp(), 'database': str(database)}
    atomic_write(path, json.dumps(receipt).encode())
    now = now or datetime.now(ZoneInfo(TIMEZONE))
    if command_args[:1] == ['--']:
        command_args = command_args[1:]

    def run():
        if job == 'verifier':
            return {'status': 'disabled', 'reason': DISABLED[job]}
        if job == 'proof-review':
            from .proof_review import load_head
            motion = any(arg.split('=', 1)[0] == '--motion-model-dir' for arg in command_args)
            installed = config.root.parent / 'vlm' / 'sam2.1-hiera-tiny'
            args = list(command_args)
            if not motion and (installed / 'model.safetensors').is_file():
                args.extend(['--motion-model-dir', str(installed)])
                motion = True
            # Detection stops while these follow-ups run, so they wait until the kitchen is quiet.
            overnight = now.hour in OVERNIGHT
            if motion and not overnight:
                args.append('--held-only')
            pending = proof_pending(config.root, motion=motion and overnight)
            observations = False
            if motion and overnight:
                store = Store(config.root)
                try:
                    observations = any(observation_queue(store))
                finally:
                    store.close()
            if not pending and not observations:
                return {'status': 'skipped', 'reason': 'No proof is held for review.'}
            if pending and not observations and load_head(config.root) is None:
                return {'status': 'skipped', 'reason': 'The adopted proof review model head is missing.'}
            with ExitStack() as stack:
                exclusive = False

                def require_exclusive():
                    nonlocal exclusive
                    if not exclusive:
                        stack.enter_context(paused_analysis(config.root, job))
                        exclusive = True

                result = execute([command, *args], require_exclusive=require_exclusive)
            ready = sum(row.get('status') == 'ready' for row in result)
            vetoed = sum(row.get('status') == 'vetoed' for row in result)
            errors = sum('error' in row for row in result)
            checked = ready + vetoed
            status = 'completed'
            if errors:
                status = 'partial' if checked else 'failed'
            reason = f'{ready} ready, {vetoed} withheld, {errors} held for retry after errors.'
            counts = {'ready': ready, 'vetoed': vetoed, 'errors': errors}
            if motion:
                packets = sum('motion_packet' in row for row in result)
                counts['motion_packets'] = packets
                counts['handling_reports'] = sum(bool(row.get('observations')) for row in result)
                counts['transfer_reviews'] = sum('packet' in row for row in result)
                reason += f' {packets} private motion packets saved.'
                if counts['handling_reports'] or counts['transfer_reviews']:
                    reason += f" Resident handling reports: {counts['handling_reports']}. Transfer reviews: {counts['transfer_reviews']}."
                if errors and packets:
                    status = 'partial'
            return {'status': status, 'reason': reason, 'checked': checked, 'proofs': counts}
        if job == 'improve':
            if now.year < 2026 or now.weekday() != 6 or not 1 <= now.hour <= 5:
                return {'status': 'skipped', 'reason': 'Outside the Sunday 1–6 AM Pacific maintenance window.'}
            with paused_analysis(config.root, job):
                return execute([command, *command_args])
        return execute([command, *command_args])

    def finish(result):
        receipt.update(result, finished_at=stamp())
        atomic_write(path, json.dumps(receipt).encode())

    def stop(signum, _frame):
        raise SystemExit(f'The scheduled service received signal {signum}.')

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        with analysis_lease(config.root, '.scheduled-maintenance.lock') as acquired:
            result = run() if acquired else {'status': 'skipped', 'reason': 'Another scheduled job is running.'}
        status = result.get('status')
        if status is None:
            status = 'adopted' if result.get('adopted') or result.get('promoted') else 'kept_current'
            if job == 'improve' and not result.get('candidate'):
                status = 'skipped'
        reason = result.get('reason')
        if job == 'learning' and result.get('id'):
            prefix = 'Camera activity was not clear. ' if status == 'skipped_busy' else ''
            reason = f"{prefix}{result['details']['truth_count']} independently checked answers available."
        finish({'status': status, 'reason': reason, **({'learning_run_id': result['id']} if result.get('id') else {}),
                **{key: result[key] for key in ('checked', 'proofs') if key in result}})
    except (Exception, SystemExit) as error:
        finish({'status': 'failed', 'reason': str(error)})
        raise
    finally:
        signal.signal(signal.SIGTERM, previous)
    return receipt
