"""Copy a private replay as-is and verify worker evidence provenance."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

PANELS = ('before', 'using1', 'using2', 'late')


def sighting_provenance(conn, root: Path, oid: int, as_of: str) -> dict:
    from wash_dishes import house_cleanup
    from wash_dishes.store import parse_stamp

    conn.row_factory = sqlite3.Row
    case = conn.execute('SELECT source, resident_id, named_at, due_at, location FROM obligations WHERE id=?', (oid,)).fetchone()
    pair = house_cleanup.sightings(conn, [oid], parse_stamp(as_of)).get(oid)
    if not pair or not case or case['source'] not in ('vision', 'baseline') or case['resident_id'] or case['named_at']:
        raise ValueError('No unnamed camera case with both retained original sightings')
    entries = []
    for sighting in pair:
        name = conn.execute('SELECT filename FROM evidence WHERE id=?', (sighting['id'],)).fetchone()[0]
        if name != Path(name).name or (root / 'media' / name).is_symlink():
            raise ValueError('Expected a regular retained snapshot')
        entries.append(sighting | {'filename': name, 'sha256': hashlib.sha256((root/'media'/name).read_bytes()).hexdigest()})
    if entries[0]['sha256'] == entries[1]['sha256']:
        raise ValueError('Repeated snapshot bytes cannot demonstrate two observations')
    result = {'id': oid, 'as_of': as_of, 'due_at': case['due_at'], 'location': case['location'], 'frames': entries}
    activity = house_cleanup.activity_receipt(root, oid, entries)
    if activity:
        result['activity'] = activity
    return result


def copy_sightings(source: Path, destination: Path, oid: int) -> dict:
    from wash_dishes.recordings import retained_segments
    from wash_dishes.store import parse_stamp

    source = source.resolve(strict=True)
    replay = json.loads((source.parent / 'replay.json').read_text())
    if replay['initial_obligations'] != 0 or replay['time_shift_seconds'] != 0:
        raise ValueError('Expected an empty-start replay using the original camera clock')
    destination.mkdir()
    (destination / 'media').mkdir()
    with closing(sqlite3.connect((source/'history.db').as_uri()+'?mode=ro', uri=True)) as original, closing(
        sqlite3.connect(destination / 'history.db'),
    ) as copy:
        original.backup(copy)
        result = sighting_provenance(copy, source, oid, replay['as_of'])
    for frame in result['frames']:
        shutil.copy2(source/'media'/frame['filename'], destination/'media'/frame['filename'])
    # Include the neighboring source files so the recording index sees real
    # boundaries and has a closed segment after each requested picture.
    times = [parse_stamp(frame['at']).timestamp() for frame in result['frames']]
    if activity := result.get('activity'):
        folder = Path('activity-reviews') / str(oid)
        (destination/folder).mkdir(parents=True)
        for name in ('review.json', 'activity1.jpg', 'activity2.jpg'):
            shutil.copy2(source/folder/name, destination/folder/name)
        times.extend(frame['at'] for frame in activity['frames'])
        if earlier := activity.get('earlier'):
            with closing(sqlite3.connect((source/'history.db').as_uri()+'?mode=ro', uri=True)) as db:
                name = db.execute('SELECT filename FROM evidence WHERE id=? AND obligation_id=?', (earlier['id'], oid)).fetchone()[0]
            if Path(name).name == name and not (source/'media'/name).is_symlink():
                shutil.copy2(source/'media'/name, destination/'media'/name)
    (destination/'buffer').mkdir()
    for start, end, path in retained_segments(source/'buffer'):
        if any(start <= at + 30 and end >= at - 30 for at in times):
            shutil.copy2(path, destination/'buffer'/path.name)
    return {'sightings': result}


def provenance(conn, root: Path, oid: int | None = None, *, withheld=False) -> dict:
    from wash_dishes import evidence_claims, league
    from wash_dishes.house import _reviewed_use
    from wash_dishes.store import parse_stamp

    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT p.*,o.source,o.due_at,o.resident_id,o.named_at,
            EXISTS(SELECT 1 FROM events n WHERE n.obligation_id=o.id
                AND n.event IN ('confirm','reassign','house_named')) human_named
            FROM proofs p JOIN obligations o ON o.id=p.obligation_id
            ORDER BY p.created_at DESC,p.obligation_id DESC""",
    ).fetchall()
    counts = dict(conn.execute('SELECT status,count(*) FROM proofs GROUP BY status'))
    result = {'counts': counts, 'proof': None, 'negative': None}
    for row in rows:
        data = json.loads(row['data'])
        key = row['obligation_id']
        if withheld:
            if (key == oid and row['status'] in ('vetoed', 'untraced', 'rejected')
                    and row['source'] in ('vision', 'baseline') and row['due_at']
                    and row['resident_id'] is None and row['named_at'] is None and not row['human_named']):
                result['negative'] = {
                    'id': key, 'status': row['status'], 'reason': data.get('reason'), 'due_at': row['due_at'],
                    'start': league.week_bounds(now=parse_stamp(row['due_at']))['start'],
                    'proof_sha256': hashlib.sha256(row['data'].encode()).hexdigest(),
                    'frames': {p.stem: hashlib.sha256(p.read_bytes()).hexdigest()
                               for p in (root / 'proofs' / str(key)).glob('*.jpg') if not p.is_symlink()},
                }
            continue
        if row['status'] != 'ready' and result['negative'] is None:
            result['negative'] = {'id': key, 'status': row['status'], 'reason': data.get('reason')}
        if result['proof'] or (oid is not None and oid != key) or not (
            row['status'] == 'ready' and row['source'] in ('vision', 'baseline')
            and row['resident_id'] is None and row['named_at'] is None and not row['human_named']
            and _reviewed_use(data, row['due_at']) and evidence_claims.proof_retained(dict(row))
        ):
            continue
        frames = {panel: evidence_claims.proof_path(root, key, panel) for panel in PANELS}
        if not all(frames.values()):
            continue
        result['proof'] = {
            'id': key, 'status': row['status'], 'source': row['source'], 'ready_review': data['review'],
            'due_at': row['due_at'], 'created_at': row['created_at'], 'resident_id': row['resident_id'],
            'start': league.week_bounds(now=parse_stamp(row['due_at']))['start'],
            'at': data['using_at'][0], 'using_at': data['using_at'], 'late_at': data['late_at'],
            'arrival_members': conn.execute(
                'SELECT count(*) FROM arrival_visit_members WHERE obligation_id=?', (key,),
            ).fetchone()[0],
            'proof_sha256': hashlib.sha256(row['data'].encode()).hexdigest(),
            'frames': {panel: hashlib.sha256(path.read_bytes()).hexdigest() for panel, path in frames.items()},
        }
    return result


def copy_replay(source: Path, destination: Path, oid: int | None, *, withheld=False) -> dict:
    source = source.resolve(strict=True)
    db = (source / 'history.db').resolve(strict=True)
    destination.mkdir()
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as original, closing(
        sqlite3.connect(destination / 'history.db'),
    ) as copy:
        original.backup(copy)
        result = provenance(copy, source, oid, withheld=withheld)
    if proof := result['negative' if withheld else 'proof']:
        folder = Path('proofs') / str(proof['id'])
        (destination / folder).mkdir(parents=True)
        for panel in proof['frames']:
            path = folder / (panel + '.jpg')
            shutil.copy2(source / path, destination / path)
        for directory in (('media',) if withheld else ('media', 'buffer')):
            if (source / directory).is_dir():
                # Keep source mtimes: the resident recording index uses each
                # segment's end time to locate the frames under test.
                shutil.copytree(source / directory, destination / directory, symlinks=True)
    return result


def resident_fixture(app, proof: dict) -> dict:
    from wash_dishes import league
    from wash_dishes.store import parse_stamp

    store = app.state.store
    # Only the disposable copy gets a sign-in account. Initialize an unconfigured
    # replay's league at the recorded week while preserving any existing history.
    league.start_week(store, now=parse_stamp(proof['due_at']))
    return {'residents': {'milo': store.add_resident('Milo Phone Acceptance')['id']},
            'house_api': hasattr(app.state, 'house')}


def copy_transfer(source: Path, destination: Path) -> dict | None:
    """Include one actual camera transfer and its original source interval in a withheld-case run."""
    from wash_dishes.recordings import retained_segments
    from wash_dishes.store import parse_stamp

    root = source / 'transfer-reviews'
    if not root.is_dir() or root.is_symlink():
        return None
    with closing(sqlite3.connect((source/'history.db').resolve().as_uri()+'?mode=ro', uri=True)) as db:
        for folder in sorted(root.iterdir()):
            receipt = folder/'review.json'
            if not folder.name.isdecimal() or folder.is_symlink() or receipt.is_symlink() or not receipt.is_file():
                continue
            data = json.loads(receipt.read_bytes())
            if data.get('status') not in ('last_seen_at_sink', 'possible_sink_transfer'):
                continue
            move = data.get('possible', data)['last_seen']
            observation = db.execute("SELECT created_at FROM events WHERE id=? AND obligation_id=? AND event='dish_picked_up'",
                                     (int(folder.name), data['obligation_id'])).fetchone()
            if not observation or data['event_id'] != int(folder.name):
                continue
            source_name = move['segment']
            if Path(source_name).name != source_name or not (source/'buffer'/source_name).is_file():
                continue
            start, end = parse_stamp(observation[0]).timestamp() - 15, move['at'] + 25
            buffer = destination/'buffer'
            buffer.mkdir(exist_ok=True)
            for first, last, path in retained_segments(source/'buffer'):
                if first <= end and last >= start:
                    shutil.copy2(path, buffer/path.name)
            package = destination/'transfer-reviews'/folder.name
            package.mkdir(parents=True)
            shutil.copy2(receipt, package/'review.json')
            return {'status': data['status'], 'at': move['at'], 'segment': source_name,
                    'sha256': hashlib.sha256((buffer/source_name).read_bytes()).hexdigest()}
    return None
