"""Earlier recorded activity near a dish's original sighting."""
from __future__ import annotations

import hmac
import json
import math
import sqlite3
import subprocess
import time
from bisect import bisect_left

from fastapi import Depends, HTTPException, Response

from . import house_visits
from .config import monitoring_areas
from .evidence_claims import valid_camera_box
from .house_footage import LINK_SECONDS
from .inventory import area_for, covered_fraction
from .putdown import JOURNAL_SAMPLE_GAP, _reach
from .store import parse_stamp
from .tracing import recorded_detections, recorded_frames
from .vision import box_iou

LOOKBACK = 60 * 60
MERGE_GAP = 12
MAX_MOMENTS = 5


def sighting(store, oid):
    """Read the original spot, even when a cleanup receipt shows a later move."""
    with store.lock:
        item = store.conn.execute(
            'SELECT created_at, box, location FROM obligations WHERE id=? AND archived_at IS NULL', (oid,),
        ).fetchone()
        if not item:
            raise HTTPException(404, 'This dish is no longer available.')
        photos = store.conn.execute("""
            SELECT created_at,capture,label FROM evidence
            WHERE obligation_id=? AND kind='snapshot'
              AND label IN ('Dish left unattended','First observed here; deposit time unknown','Before it was put down')
            ORDER BY created_at,id
        """, (oid,)).fetchall()
        visits = house_visits.catalog(store, [oid])
        settings = store.settings()

    box = json.loads(item['box']) if item['box'] else None
    first = next((p for p in photos if p['label'] != 'Before it was put down'), None)
    at = parse_stamp(first['created_at'] if first else item['created_at']).timestamp()
    if first and valid_camera_box(captured := json.loads(first['capture']).get('box')):
        box = captured
    absences = [parse_stamp(p['created_at']).timestamp() for p in photos if p['label'] == 'Before it was put down']
    for visit in visits:
        window = visit['capture'].get('window', {})
        if (oid in visit['dish_ids'] and window.get('arrival_recorded') is True
                and isinstance(window.get('before'), (int, float))):
            absences.append(window['before'])
    start = max(at - LOOKBACK, time.time() - settings['buffer_hours'] * 3600,
                max((t for t in absences if t < at), default=0))
    areas = monitoring_areas(settings)
    area = next((a for a in areas if a['name'] == item['location']), None)
    if area is None and valid_camera_box(box):
        area = area_for(box, areas)
    return start, at, box, area, item['location'] or (area['name'] if area else '')


def presence_visits(frames, segments, start, end, box, area):
    """Group nearby detections without adding time for interruptions in observed presence."""
    visits = []
    previous = None
    box = box if valid_camera_box(box) else None
    for frame in frames:
        at = frame['at']
        if not start <= at < end:
            continue
        i = bisect_left(segments, at, key=lambda s: s.end)
        segment = segments[i] if i < len(segments) and at >= segments[i].end - 10 else None
        people = [
            d for d in frame['detections']
            if d['kind'] == 'person' and d['score'] >= .3 and valid_camera_box(d['box'])
            and (box and _reach(box, d['box']) <= .10
                 or area and covered_fraction(d['box'], area) >= .1)
        ] if segment else []
        if not people:
            previous = None
            continue
        person = max(people, key=lambda d: d['score'] * d['box'][2] * d['box'][3])
        if not visits or at - visits[-1]['end'] > MERGE_GAP:
            visits.append({'start': at, 'end': at, 'seconds': 0, 'samples': []})
        visit = visits[-1]
        if previous is not None and at - previous <= JOURNAL_SAMPLE_GAP:
            visit['seconds'] += at - previous
        visit['end'] = at
        visit['samples'].append((at, segment, person))
        previous = at
    return visits


def representative(samples):
    # Favor a clear, stable view over the edge of the moment. Journal times and
    # segment clocks are approximate, especially when someone is moving fast.
    def rank(i):
        at, _, person = samples[i]
        box = person['box']
        neighbors = sum(
            abs(samples[j][0] - at) <= 3 and box_iou(box, samples[j][2]['box']) >= .4
            for j in (i - 1, i + 1) if 0 <= j < len(samples)
        )
        return neighbors, person['score'] * box[2] * box[3]

    return samples[max(range(len(samples)), key=rank)][:2]


def signature(footage, chunk, at, uid, exp):
    return footage.signature(f'presence:{chunk}:{at}', uid, exp)


def moments(house, oid, uid):
    start, end, box, area, location = sighting(house.store, oid)
    result = {'location': location, 'moments': []}
    if start >= end or not area and not valid_camera_box(box):
        return result
    segments = house.footage.inventory()
    if not segments or segments[0].end - 10 >= end or segments[-1].end < start:
        return result
    try:
        with recorded_detections(house.store.root / 'journal.db') as journal:
            visits = presence_visits(recorded_frames(journal, start, end), segments, start, end, box, area)
    except sqlite3.Error as exc:
        if not (house.store.root / 'journal.db').exists():
            return result
        raise HTTPException(503, 'Earlier camera activity is unavailable. Try again.') from exc

    exp = int(time.time()) + LINK_SECONDS
    for visit in reversed(visits[-MAX_MOMENTS:]):
        at, segment = representative(visit.pop('samples'))
        sig = signature(house.footage, segment.id, at, uid, exp)
        url = (f'{house.config.public_origin}/house/footage/presence/{segment.id}.jpg'
               f'?at={at}&uid={uid}&exp={exp}&sig={sig}')
        result['moments'].append(visit | {'at': at, 'thumbnail_url': url})
    return result


def thumbnail(footage, chunk, at):
    segment = footage.source(chunk)
    duration = footage.probe(segment)
    offset = at - (segment.end - duration)
    if not 0 <= offset <= duration:
        raise HTTPException(404, 'There is a recording gap at this time.')
    # Trim after decoding so a TS seek does not jump past the selected picture.
    try:
        run = subprocess.run(
            ['nice', '-n', '10', 'ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-i', str(segment.path),
             '-an', '-filter_threads', '1', '-vf', f'trim=start={min(offset, max(0, duration - .25)):.6f},scale=320:-2',
             '-frames:v', '1', '-threads', '1', '-f', 'image2pipe', '-c:v', 'mjpeg', '-'],
            capture_output=True, check=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(503, 'Could not read this recording.') from exc
    if not run.stdout:
        raise HTTPException(404, 'The selected picture is unavailable.')
    return run.stdout


def install(router, house):
    @router.get('/api/dishes/{oid}/prior-presence')
    def prior_presence(oid: int, resident=Depends(house.resident)):
        return moments(house, oid, resident['id'])

    @router.get('/footage/presence/{chunk}.jpg')
    def presence_thumbnail(chunk: str, at: float, uid: int, exp: int, sig: str):
        now = int(time.time())
        if (not math.isfinite(at) or not now < exp <= now + LINK_SECONDS or not sig.isascii()
                or not hmac.compare_digest(signature(house.footage, chunk, at, uid, exp), sig)):
            raise HTTPException(403, 'This footage link expired or is invalid. Open the dish again.')
        house.footage.member(uid)
        with house.media_budget.admit(f'presence:{uid}'):
            return Response(thumbnail(house.footage, chunk, at), media_type='image/jpeg')
