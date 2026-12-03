"""Record the installed inputs and restore a private, disconnected copy."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

from .media import atomic_write
from .scheduled import overview
from .store import IDENTITY_WEIGHTS_FILE, stamp

MANIFEST = 'installation-manifest.json'
TREE_ROOT = Path(__file__).resolve().parent.parent
MODEL_EXTENSIONS = {'.pt', '.onnx', '.engine', '.safetensors', '.json', '.model', '.npy', '.npz', '.bin'}
DATA_DIRECTORIES = ('buffer', 'media', 'models', 'references', 'faces', 'proofs', 'dataset', 'traces', 'learning', 'scheduled-jobs')
DATA_FILES = ('view-reference.npy', 'view-reference-anchor.npz', IDENTITY_WEIGHTS_FILE, 'identity-fit-last.json')
VLM_DIRECTORY = Path('vlm/qwen3.5-2b')
MOTION_DIRECTORY = Path('vlm/sam2.1-hiera-tiny')
RELEASE_INVENTORY = 'release-source.json'
SOURCE_INPUTS = ('wash_dishes', 'scripts', 'requirements-core.lock', 'requirements-vision.txt', 'pyproject.toml')


def digest(path):
    checksum = hashlib.sha256()
    with path.open('rb') as content:
        for block in iter(lambda: content.read(1024 * 1024), b''):
            checksum.update(block)
    return checksum.hexdigest()


def source_version(repo, directory):
    if (repo / '.git').exists():
        inventory = subprocess.check_output(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', *directory], cwd=repo)
        paths = sorted(set(path for path in inventory.decode().split('\0') if path))
    else:
        release = json.loads((repo / RELEASE_INVENTORY).read_text())
        paths = [path for path in release['files'] if Path(path).parts[0] in directory]
        if any('..' in Path(path).parts or not (repo / path).is_file() for path in paths):
            raise ValueError('The installed source is missing a file from the release inventory.')
    files = {path: digest(repo / path) for path in paths if (repo / path).is_file()}
    tree = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    return {'sha256': tree, 'files': files}


def database_settings(root):
    with closing(sqlite3.connect((root / 'history.db').resolve().as_uri() + '?mode=ro', uri=True)) as db:
        data = dict(db.execute("SELECT key,value FROM settings WHERE key IN ('areas','zones','detector_path')"))
        return db.execute('PRAGMA user_version').fetchone()[0], {key: json.loads(value) for key, value in data.items()}


def backup_detector(root, value, manifest_database):
    configured = Path(value).expanduser()
    original = Path(manifest_database).parent
    if not configured.is_absolute():
        return root / configured, False
    if configured.is_relative_to(original):
        return root / configured.relative_to(original), False
    return root / 'models' / ('backup-configured-detector' + configured.suffix), True


def runtime_assets(root, *, manifest_database=None):
    schema, settings = database_settings(root)
    detector = settings.get('detector_path')
    paths = [p for folder in (root / 'models', root.parent / VLM_DIRECTORY, root.parent / MOTION_DIRECTORY) for p in folder.rglob('*')
             if p.suffix in MODEL_EXTENSIONS and p.is_file()]
    identity = root / IDENTITY_WEIGHTS_FILE
    if identity.is_file():
        paths.append(identity)
    models = {p.relative_to(root.parent).as_posix(): digest(p) for p in sorted(paths)}
    if detector:
        if manifest_database is None:
            path = Path(detector).expanduser().resolve()
        else:
            path, external = backup_detector(root, detector, manifest_database)
            if external:
                models.pop(path.relative_to(root.parent).as_posix(), None)
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError('The configured detector must be inside the private backup.')
        models['configured_detector'] = digest(path) if path.is_file() else None
    slices = [root / 'view-reference.npy', *(root / 'references').glob('*.npy')]
    return {'database_schema': schema, 'models': models,
            'calibration': {'areas': settings.get('areas'), 'zones': settings.get('zones'),
                            'files': {p.relative_to(root).as_posix(): digest(p) for p in sorted(slices) if p.is_file()}}}


def manifest(config, *, units: Path, frontend_revision: str | None, repo: Path = TREE_ROOT):
    database = config.existing_database()
    if not units.is_dir():
        raise ValueError('Supply the installed or rendered systemd unit directory.')
    from .jetson_units import render
    expected, _ = render(repo, config.root.parent)
    missing = [name for name in expected if not units.joinpath(name).is_file()]
    if missing:
        raise ValueError(f'Unit directory is missing {", ".join(missing)}.')
    revision = (subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
                if (repo / '.git').exists() else json.loads((repo / RELEASE_INVENTORY).read_text())['revision'])
    tree = source_version(repo, SOURCE_INPUTS)
    web = source_version(repo, ['house-site'])
    jobs = overview(config.root)
    definitions = [units / name for name in expected]
    definitions.extend(path for name in expected for path in (units / (name + '.d')).glob('*.conf'))
    unit_manifest = {path.relative_to(units).as_posix(): digest(path) for path in sorted(definitions)}
    previous = config.root / MANIFEST
    if previous.is_file() and frontend_revision is None:
        frontend_revision = json.loads(previous.read_text()).get('frontend', {}).get('deployed_revision')
    value = {'version': 1, 'captured_at': stamp(), 'database': str(database),
             'application': {'revision': revision, 'source_sha256': tree['sha256']},
             'frontend': {'deployed_revision': frontend_revision, 'source_sha256': web['sha256'], 'assets': web['files']},
             'units': unit_manifest, 'jobs': [{k: v for k, v in job.items() if k != 'last'} for job in jobs],
             **runtime_assets(config.root)}
    atomic_write(previous, (json.dumps(value, indent=2) + '\n').encode())
    return previous


def _backup_database(source, target):
    with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as original:
        with closing(sqlite3.connect(target)) as copy:
            original.backup(copy)


def _copy_private_tree(source, destination):
    def exclude(_folder, names):
        return [name for name in names if name.startswith('.') or name.endswith(('.tmp', '-shm', '-wal'))]

    shutil.copytree(source, destination, ignore=exclude)


def restore_copy(source: Path, destination: Path, *, repo: Path = TREE_ROOT):
    """Restore an existing, privately staged backup to a new isolated data base."""
    source, destination = source.resolve(), destination.resolve()
    if destination.exists() or destination.is_relative_to(source):
        raise ValueError('Restore to a new directory outside the source backup.')
    root = source / 'live'
    provenance = json.loads((root / MANIFEST).read_text())
    if provenance.get('version') != 1:
        raise ValueError('The backup needs a version 1 installation manifest.')
    if provenance['application']['source_sha256'] != source_version(repo, SOURCE_INPUTS)['sha256']:
        raise ValueError('Use the application source recorded by the backup manifest.')
    if provenance['frontend']['source_sha256'] != source_version(repo, ['house-site'])['sha256']:
        raise ValueError('Use the frontend source recorded by the backup manifest.')
    expected = runtime_assets(root, manifest_database=provenance['database'])
    for key in ('database_schema', 'models', 'calibration'):
        if provenance.get(key) != expected[key]:
            raise ValueError(f'The backup differs from its manifest: {key}.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.dish-restore-', dir=destination.parent) as temporary:
        staging = Path(temporary) / 'installation'
        live = staging / 'live'
        live.mkdir(parents=True, mode=0o700)
        staging.chmod(0o700)
        for name in DATA_DIRECTORIES:
            if (root / name).is_dir():
                _copy_private_tree(root / name, live / name)
        for name in DATA_FILES:
            if (root / name).is_file():
                shutil.copy2(root / name, live / name)
        for name in ('history.db', 'journal.db'):
            if (root / name).is_file():
                _backup_database(root / name, live / name)
                (live / name).chmod(0o600)
        for directory in (VLM_DIRECTORY, MOTION_DIRECTORY):
            if (source / directory).is_dir():
                (staging / directory).parent.mkdir(mode=0o700, exist_ok=True)
                _copy_private_tree(source / directory, staging / directory)
        _, settings = database_settings(live)
        detector = settings.get('detector_path')
        with closing(sqlite3.connect(live / 'history.db')) as db, db:
            db.execute("DELETE FROM settings WHERE key IN ('camera','notify_url','dashboard_url')")
            db.execute("INSERT INTO settings VALUES('camera_enabled','false') ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            db.execute("UPDATE residents SET notify_url=''")
            if detector:
                model, _ = backup_detector(root, detector, provenance['database'])
                if not model.is_file():
                    raise ValueError('The configured detector does not exist in the private backup.')
                target = live / model.relative_to(root)
                if not target.is_file():
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.copy2(model, target)
                db.execute("UPDATE settings SET value=? WHERE key='detector_path'",
                           (json.dumps(str(destination / 'live' / target.relative_to(live))),))
            if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('The restored household database failed its integrity check.')
        atomic_write(live / MANIFEST, (json.dumps(provenance, indent=2) + '\n').encode())
        staging.rename(destination)
    return destination / 'live'
