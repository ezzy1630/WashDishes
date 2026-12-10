"""Link a retained cleanup sighting to an earlier, visible handling sequence at that spot."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from . import house_cleanup, proof_motion
from .journal import Journal
from .media import atomic_write
from .process_lock import process_lock
from .putdown import _distance, _jpeg_patch, _reach, samples
from .recordings import retained_segments
from .store import parse_stamp, utcnow
from .tracing import recorded_photos
from .use_encoder import Scorer


def return_candidates(observations):
    """Find a changed spot that settles back to its photographed appearance."""
    ordered = sorted(observations)
    matches, changes, returns = [], [], []
    last = None
    start = 0
    for index, (at, delta) in enumerate(ordered):
        if last is not None and at - last > 5:
            matches, changes = [], []
            start = index
        last = at
        if delta <= .4:
            matches.append(at)
            if len(matches) == 3 and len(changes) >= 2:
                returns.append((matches[0], start))
                changes = []
        elif delta >= .55:
            changes.append(at)
            matches = []
        else:
            matches = []
    if not returns:
        return []
    settled, start = returns[-1]
    # A short interruption during settling can hide the best view of a moving
    # vessel. Investigate the earlier matching observation as its own candidate.
    recent = [(t, d) for t, d in ordered[start:] if settled-15 <= t < settled]
    earlier = next((a for (a, d), (b, e) in zip(recent, recent[1:]) if d <= .4 and e <= .4 and 0 < b-a <= 3), None)
    return [earlier, settled] if earlier is not None else [settled]


def activity_items(store, now):
    with store.lock:
        return [item for item in house_cleanup.items(store, now) if item.get('sightings')]


def pending_activity(store, now, segments):
    return [item for item in activity_items(store, now) if segments
            and parse_stamp(item['sightings'][0]['at']).timestamp() >= segments[0][0]
            and not (store.root/'activity-reviews'/str(item['id'])).exists()]


def select_activity(rows):
    # A later observation with a different person leaves the activity ambiguous.
    clear = sorted((row for row in rows if row.get('use_score', 0) >= .90), key=lambda row: row['at'])
    if not clear or len({r['actor_run'] for r in clear}) != 1:
        return []
    spaced = []
    for row in clear:
        if not spaced or row['at'] - spaced[-1]['at'] >= 3:
            spaced.append(row)
    return [spaced[0], clear[-1]] if len(spaced) >= 3 else []


def collect(store, item, segments, journal, motion, model, device, stage, *, require_exclusive=None):
    first, late = item['sightings']
    evidence = store.evidence(first['id'])
    logged = parse_stamp(first['at']).timestamp()
    box = first['box']
    ref = _jpeg_patch((store.root/'media'/evidence['filename']).read_bytes(), box)
    deadline = time.monotonic()+90
    observations = {q.at: _distance(q.patch, ref) for seg in segments if logged-600 <= seg[1] and seg[0] < logged
                    for q in samples(seg, box, deadline=deadline) if logged-600 <= q.at <= logged}
    result = {'first': first['id'], 'late': late['id'], 'frames': []}
    for i, at in enumerate(return_candidates(observations.items())):
        frame = recorded_photos(segments, [at], deadline=time.monotonic()+45).get(at)
        if not frame:
            continue
        at, jpeg = frame
        nearby = [(abs(r['at']-at), d['box']) for r in journal.frames(at-15, at+8)
                  for d in r['detections'] if d['kind'] == 'person' and _reach(box, d['box']) <= .04]
        if not nearby:
            continue
        data = {'box': box, 'left_at': at, 'person_box': min(nearby, key=lambda p: p[0])[1]}
        sources = {}
        output = stage/f'trace-{i}'
        packet = proof_motion.trace(store.root, item['id'], data, motion, output, device,
                                    sources=sources, anchor_picture=jpeg, require_exclusive=require_exclusive)
        scores = proof_motion.score_motion(store.root, packet, None, output, device, sources=sources, temporal=model)
        selected = select_activity(scores['candidates'])
        for j, row in enumerate(selected, 1):
            atomic_write(stage/f'activity{j}.jpg', sources[row['source_segment'], row['at']])
            result['frames'].append({key: row[key] for key in ('at', 'box', 'person_box', 'source_segment')})
        shutil.rmtree(output)
        if selected:
            result['return_at'] = at
            with store.lock:
                before = store.conn.execute("""SELECT id,filename,created_at FROM evidence
                    WHERE obligation_id=? AND label='Before it was put down' AND expired=0
                    AND created_at<? ORDER BY created_at DESC LIMIT 1""",
                    (item['id'], first['at'])).fetchone()
            if before and parse_stamp(before['created_at']).timestamp() < selected[0]['at']:
                source = store.root/'media'/before['filename']
                if source.is_file() and not source.is_symlink() and source.parent == store.root/'media':
                    result['earlier'] = {'id': before['id'], 'at': before['created_at'], 'box': box}
            break
    return result


def review_activity(store, motion: Path, encoder: Path, head: Path, device=None, *, now=None, limit=4, require_exclusive=None):
    """Create anonymous observation packets only. Attribution has a separate worker and table."""
    now = now or utcnow()
    parent = store.root/'activity-reviews'
    parent.mkdir(exist_ok=True, mode=0o700)
    segments = retained_segments(store.root/'buffer')
    if not segments:
        return []
    model = None
    result = []
    with process_lock(store.root, 'activity-reviews'), Journal(store.root/'journal.db') as journal:
        for folder in parent.iterdir():
            if folder.name.isdecimal() and folder.is_dir() and not folder.is_symlink():
                # A retained snapshot and its original camera file have independent expiry.
                if folder.stat().st_mtime < time.time() - 7*86400:
                    shutil.rmtree(folder)
        for item in pending_activity(store, now, segments):
            target = parent/str(item['id'])
            if model is None:
                model = Scorer(encoder, head)
                if device is None:
                    import torch
                    device = 'cuda' if torch.cuda.is_available() else 'cpu'
            with TemporaryDirectory(dir=parent) as work:
                stage = Path(work)/'packet'
                stage.mkdir()
                packet = collect(store, item, segments, journal, motion, model, device, stage,
                                 require_exclusive=require_exclusive)
                atomic_write(stage/'review.json', json.dumps(packet).encode())
                stage.rename(target)
            result.append({'dish': item['id'], 'observations': len(packet['frames'])})
            if len(result) == limit:
                break
    return result
