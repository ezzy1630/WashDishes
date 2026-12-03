"""Render the Jetson's systemd user services from one repository-owned source."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .config import is_store_directory
from .scheduled import DISABLED, JOBS, TIMEZONE


def _text(value):
    value = str(value)
    if '\n' in value or '\r' in value:
        raise ValueError('Service paths cannot contain newlines.')
    return value.replace('%', '%%')


def _arg(value):
    return json.dumps(_text(value), ensure_ascii=False)


def render(repo: Path, base: Path, periods=()):
    python = f'{_arg(repo / ".venv/bin/python")} -m wash_dishes'
    common = f'''WorkingDirectory={_text(repo)}
Environment={_arg(f"WASHDISHES_DATA_DIR={base}")}
Environment=PYTHONUNBUFFERED=1
Environment={_arg(f"WASHDISHES_TIMEZONE={TIMEZONE}")}
Environment={_arg(f"PATH={repo}/.tools/bin:/usr/local/bin:/usr/bin:/bin")}
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full'''
    units = {}
    for suffix, name, command, restart, dependencies in (
        ('recorder', 'Camera recorder', 'record', 'always', 'network-online.target'),
        ('', 'Kitchen dashboard and resident API', 'serve --external-analysis', 'on-failure', 'network-online.target dish-watch-recorder.service'),
        ('analysis', 'Camera analysis and evidence workers', 'analyze', 'on-failure', 'dish-watch.service dish-watch-recorder.service'),
    ):
        unit = 'dish-watch' + (f'-{suffix}' if suffix else '')
        analysis = 'Environment=WASHDISHES_PROOF_REVIEW=1\n' if suffix == 'analysis' else ''
        units[f'{unit}.service'] = f'''[Unit]
Description=Dish Watch: {name}
After={dependencies}
Wants={dependencies}

[Service]
Type=exec
{common}
{analysis}ExecStart=:{python} {command}
Restart={restart}
RestartSec=5
TimeoutStopSec=75

[Install]
WantedBy=default.target
'''
    enabled = {job: default or (job == 'improve' and bool(periods)) for job, (_, _, _, default) in JOBS.items()}
    database = _arg(base / 'live' / 'history.db')
    for job, (_, name, calendar, _) in JOBS.items():
        unit = f'dish-watch-{job}'
        invoke = f':{python} scheduled-job --expect-database {database}'
        args = ''.join(f' --truth {_arg(truth)} --footage {_arg(footage)}' for truth, footage in periods) if job == 'improve' else ''
        # The Jetson keeps the VLM's Transformers install outside the detector environment.
        review_env = f'Environment={_arg(f"PYTHONPATH={base}/vlm/site")}\n' if job == 'proof-review' else ''
        # The same timestamp and failure receipt are visible for an empty queue and a real run.
        units[f'{unit}.service'] = f'''[Unit]
Description=Dish Watch: {name}
After=dish-watch.service
{f'Documentation=file:{repo}/docs/jetson-operations.md' if job in DISABLED and " " not in str(repo) else ""}

[Service]
Type=oneshot
{common}
{review_env}Nice=10
TimeoutStartSec={'45min' if job == 'proof-review' else '6h'}
ExecStart={invoke} {job}{args}
ExecStopPost={invoke} --interrupted {job}
'''
        units[f'{unit}.timer'] = f'''[Unit]
Description=Dish Watch: {name}

[Timer]
OnCalendar={calendar} {TIMEZONE}
Persistent={'true' if job == 'identity' else 'false'}

[Install]
WantedBy=timers.target
'''
    return units, enabled


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', type=Path)
    parser.add_argument('base', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('periods', nargs='*', type=Path, metavar='TRUTH_OR_FOOTAGE')
    parser.add_argument('--previous-policy', type=Path, help='Keep an explicitly configured weekly schedule on reinstall')
    parser.add_argument('--disable-improve', action='store_true', help='Turn off weekly detector retraining')
    args = parser.parse_args()
    if is_store_directory(args.base):
        parser.error('Use the parent that contains the live data directory.')
    if args.disable_improve and args.periods:
        parser.error('Either supply evaluation windows or disable weekly retraining.')
    if len(args.periods) % 2:
        parser.error('Provide a truth file and recorded footage folder for each evaluation window.')
    periods = [(truth.resolve(), footage.resolve()) for truth, footage in zip(args.periods[::2], args.periods[1::2])]
    if not periods and not args.disable_improve and args.previous_policy and args.previous_policy.is_file():
        saved = json.loads(args.previous_policy.read_text())
        periods = [(Path(truth), Path(footage)) for truth, footage in saved.get('improvement_periods', [])]
    if any(not truth.is_file() or not footage.is_dir() for truth, footage in periods):
        parser.error('A truth file or its recorded footage folder is missing.')
    units, enabled = render(args.repo.resolve(), args.base.resolve(), periods)
    args.destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, content in units.items():
        args.destination.joinpath(name).write_text(content)
    policy = {'version': 1, 'enabled': enabled, 'improvement_periods': [[str(t), str(f)] for t, f in periods]}
    args.destination.joinpath('installed.json').write_text(json.dumps(policy, indent=2) + '\n')


if __name__ == '__main__':
    main()
