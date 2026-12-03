"""Resident-directed, local searches of the same retained footage used by playback."""
from __future__ import annotations

import logging
import math
import os
import sqlite3
import subprocess
import threading
import time
import uuid
from bisect import bisect_left
from contextlib import ExitStack, suppress

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .tracing import (
    ObjectAppearance,
    follow_object,
    recorded_detections,
    recorded_frames,
    recorded_photos,
    recording_gaps,
)

log = logging.getLogger(__name__)
HORIZON = 90 * 60
SEARCH_SECONDS = 75
LIFETIME = 15 * 60


class InvestigationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    at: float
    box: list[float] = Field(min_length=4, max_length=4)

    @field_validator('at')
    @classmethod
    def valid_time(cls, at):
        if not math.isfinite(at) or at <= 0:
            raise ValueError('Choose a retained recording time.')
        return at

    @field_validator('box')
    @classmethod
    def valid_box(cls, box):
        if not all(math.isfinite(v) for v in box):
            raise ValueError('Draw a box around the object.')
        x, y, w, h = box
        if min(x, y) < 0 or min(w, h) < .005 or x + w > 1.000001 or y + h > 1.000001:
            raise ValueError('The selected box must fit inside the picture.')
        return box


def _moment(at, label, kind, **fields):
    return {'at': at, 'label': label, 'kind': kind, 'footage_url': f'/footage?at={at:.3f}', **fields}


def _direction_samples(at):
    from itertools import zip_longest

    from .story_use import scan_order

    nearby = list(range(2, 18, 2))
    middle = list(range(20, 360, 20))
    far = list(range(360, HORIZON + 1, 180))
    # A stalled search should still have reached both the nearby activity and
    # coarse points throughout the retained window.
    orders = (nearby, (middle[i] for i in scan_order(len(middle))),
              (far[i] for i in scan_order(len(far))))
    for round_ in zip_longest(*orders):
        for distance in round_:
            if distance is not None:
                yield at - distance
                yield at + distance


def _moved(a, b):
    from .vision import box_iou
    return box_iou(a['box'], b['box']) < .35


def _journal_view(connection, at, box):
    from .proof_checks import _body, _coverage
    from .putdown import _reach

    if connection is None:
        return None, None, False
    try:
        frame = min(recorded_frames(connection, at - 1.25, at + 1.25), key=lambda f: abs(f['at'] - at), default=None)
    except sqlite3.Error:
        return None, None, False
    if frame is None:
        return None, None, False
    people = [d for d in frame['detections'] if d['kind'] == 'person' and d['score'] >= .3]
    nearby = [p for p in people if _reach(box, p['box']) <= .065]
    actor = nearby[0].get('track_id') if len(nearby) == 1 else None
    hidden = any(_coverage(box, _body(p['box'])) > .45 for p in people)
    return len(nearby), actor, hidden


def _scan(footage, anchor, journal, areas, *, deadline):
    from .inventory import area_for

    at, box = anchor['at'], anchor['box']
    sources = footage.inventory()
    ends = [s.end for s in sources]
    durations, groups, unreadable = {}, {}, set()

    def segment(index):
        s = sources[index]
        if index not in durations:
            try:
                current = footage.source(s.id)
                durations[index] = footage.probe(current)
            except HTTPException:
                durations[index] = 0
        return s.end - durations[index], s.end, s.path

    def index_for(wanted):
        i = bisect_left(ends, wanted)
        if i < len(ends) and ends[i] - 60 <= wanted:
            return i
        return None

    def schedule(times):
        for wanted in times:
            i = index_for(wanted)
            if i is not None:
                groups.setdefault(i, []).append(wanted)

    def read(i, times, limit=deadline):
        first, last, path = segment(i)
        inside = [wanted for wanted in times if first <= wanted < last]
        if not inside:
            return {}
        got = recorded_photos([(first, last, path)], inside, deadline=limit)
        if not got and time.monotonic() < limit:
            unreadable.add((first, last))
        return got

    choice = index_for(at)
    selected = None
    if choice is not None:
        first, last, _ = segment(choice)
        if first <= at <= last:
            seek = min(at, last - .1)
            selected = read(choice, [seek]).get(seek)
    if selected is None:
        raise LookupError('The selected frame has expired, falls in a recording gap, or could not be decoded.')
    template = ObjectAppearance(selected[1], box)
    start, end = at - HORIZON, at + HORIZON
    lo, hi = bisect_left(ends, start), bisect_left(ends, end) + 1
    indexed = [(max(s.end - 10, sources[i - 1].end) if i else s.end - 10, s.end, s.path)
               for i, s in enumerate(sources[lo:hi], lo)]
    kept_start = max(start, sources[0].end - 10)
    kept_end = min(end, sources[-1].end)
    gaps = recording_gaps(indexed, kept_start, kept_end, tolerance=4)
    if start < kept_start:
        gaps.append({'start': start, 'end': kept_start, 'kind': 'outside_retention'})
    if kept_end < end:
        gaps.append({'start': kept_end, 'end': end, 'kind': 'outside_retention'})
    observations = {}
    connection = None

    def inspect(at, jpeg, hinted_box=None):
        candidates = template.candidates(jpeg)
        if candidates and candidates[0]['similarity'] >= .65:
            best = candidates[0]
            alternatives = [c for c in candidates[1:] if c['similarity'] >= best['similarity'] - .09]
            if hinted_box and _moved(best, {'box': hinted_box}):
                alternatives.append({'box': hinted_box, 'similarity': None})
        elif hinted_box:
            best = {'box': hinted_box, 'similarity': None}
            alternatives = []
        else:
            return None
        nearby, actor, hidden = _journal_view(connection, at, best['box'])
        if hidden:
            return None
        area = area_for(best['box'], areas)
        return best | {'area': area['name'] if area else None, 'people_nearby': nearby,
                       'actor': actor, 'alternatives': alternatives}

    def pictures(times, limit=deadline):
        groups.clear()
        schedule(times)
        got = {}
        for i, times in groups.items():
            if time.monotonic() >= limit:
                break
            got.update(read(i, times, limit))
        return got

    with ExitStack() as stack:
        with suppress(sqlite3.Error):
            connection = stack.enter_context(recorded_detections(journal))
        coarse_limited = False
        if template.usable:
            now = time.monotonic()
            coarse_limit = now + (deadline - now) * .68
            for wanted, (picture_at, jpeg) in pictures(_direction_samples(at), coarse_limit).items():
                if time.monotonic() >= deadline:
                    break
                observations[wanted] = (picture_at, inspect(picture_at, jpeg))
            coarse_limited = time.monotonic() >= coarse_limit
            anchor_view = inspect(selected[0], selected[1]) or anchor
            observations[at] = (selected[0], anchor_view)
            observed = sorted(observations.items())
            changes = [(b-a, a, b) for (a, (_, first)), (b, (_, second)) in zip(observed, observed[1:])
                       if 3 <= b-a <= 180 and (bool(first) != bool(second)
                                               or first and second and _moved(first, second))]
            for _, a, b in sorted(changes, key=lambda c: (min(abs(c[1]-at), abs(c[2]-at)), c[0]))[:4]:
                if time.monotonic() >= deadline:
                    break
                # Track densely from a visible end. Wide intervals also get
                # coarser samples to locate a possible new place.
                step = max(2, math.ceil((b-a)/7))
                from_left = bool(observations[a][1])
                origin = a if from_left else b
                direction = 1 if from_left else -1
                nearby = [origin + direction * k * .5 for k in range(1, 13) if a < origin + direction * k * .5 < b]
                coarse = [a + offset for offset in range(step, math.ceil(b-a), step)]
                photos = pictures(dict.fromkeys([origin, *nearby, *coarse]))
                prior = photos.get(origin)
                hint = observations[origin][1]
                for wanted in nearby:
                    current = photos.get(wanted)
                    if not current:
                        prior = hint = None
                        continue
                    seen_at, jpeg = current
                    predicted = (follow_object(prior[1], jpeg, hint['box'])
                                 if prior and hint and not hint.get('alternatives') and abs(prior[0]-seen_at) <= .9 else None)
                    hint = inspect(seen_at, jpeg, predicted)
                    observations[wanted] = seen_at, hint
                    prior = current
                for wanted in coarse:
                    if wanted not in observations and wanted in photos:
                        seen_at, jpeg = photos[wanted]
                        observations[wanted] = seen_at, inspect(seen_at, jpeg)
            observations.pop(at, None)

    for first, last in sorted(unreadable):
        gaps.append({'start': first, 'end': last, 'kind': 'unreadable'})
    gaps.sort(key=lambda g: g['start'])
    segments = [anchor]
    observations_by_time = {}
    previous = None
    # An unseen or ambiguous frame breaks a track, even when later pixels resemble the selection.
    in_order = [*observations.values(), (at, anchor | {'actor': None, 'alternatives': [], 'area': None})]
    for sample_at, view in sorted(in_order, key=lambda sample: sample[0]):
        if view is None:
            previous = None
            continue
        prior = previous
        previous = (sample_at, view)
        if sample_at == at:
            continue
        ambiguous = bool(view['alternatives'])
        same_spot = prior and not _moved(prior[1], view)
        separated = prior and any(g['start'] < sample_at and g['end'] > prior[0] for g in gaps)
        adjacent = bool(prior and sample_at - prior[0] <= 6 and not separated and not prior[1]['alternatives'])
        changed_actor = bool(prior and prior[1]['actor'] is not None and view['actor'] is not None and prior[1]['actor'] != view['actor'])
        area = (' · ' + view['area']) if view['area'] else ''
        if ambiguous:
            label, kind = 'Similar objects visible · possible swap', 'ambiguous'
        elif adjacent and changed_actor:
            label, kind = 'Possible handoff' + area, 'handoff'
        elif adjacent and not same_spot:
            label, kind = 'Possible move' + area, 'sighting'
        else:
            label, kind = 'Possible sighting' + area, 'sighting'
        observations_by_time[sample_at] = 'short_track' if adjacent and not ambiguous else 'unresolved'
        last = segments[-1]
        if (kind == 'sighting' and last['kind'] == kind and adjacent and same_spot
                and last['area'] == view['area'] and last['people_nearby'] == view['people_nearby']):
            last.update(end_at=sample_at, samples=last['samples'] + 1)
            continue
        segments.append(_moment(sample_at, label, kind, box=view['box'], area=view['area'],
                                similarity=view['similarity'], alternatives=view['alternatives'],
                                people_nearby=view['people_nearby'], end_at=sample_at, samples=1,
                                uncertainty=('Multiple positions look similar.' if ambiguous else
                                             'Different people were near these views. Check what they did.' if kind == 'handoff' else
                                             'Short movement link. Check that this is the same object.' if view['similarity'] is None else
                                             'Appearance match. Check that this is the same object.')))
    segments.sort(key=lambda s: s['at'])
    links = []
    for first, second in zip(segments, segments[1:]):
        previous_end = first.get('end_at', first['at'])
        has_gap = any(g['start'] < second['at'] and g['end'] > previous_end for g in gaps)
        status = 'recording_gap' if has_gap else observations_by_time.get(second['at'], 'unresolved')
        links.append({'from': previous_end, 'to': second['at'], 'status': status})
    return {'segments': segments, 'links': links, 'gaps': gaps,
            'coverage': {'start': start, 'end': end, 'sampled': len(observations) + 1,
                         'clock_estimated': True, 'budget_exhausted': coarse_limited or time.monotonic() >= deadline},
            'message': (None if template.usable else 'The selection is too small or has too little detail to search reliably.')}


class Investigations:
    def __init__(self, house):
        self.house = house
        self.lock = threading.Lock()
        self.jobs = {}
        self.active = None

    def _prune(self):
        now = time.monotonic()
        self.jobs = {key: entry for key, entry in self.jobs.items() if key == self.active or entry[1] > now}

    def start(self, resident_id, request):
        with self.lock:
            self._prune()
            if self.active:
                owner, _, result = self.jobs[self.active]
                if owner == resident_id and result['segments'][0]['at'] == request.at and result['segments'][0]['box'] == request.box:
                    return result
                raise HTTPException(429, 'An investigation is running. Try again shortly.', headers={'Retry-After': '5'})
            if len(self.jobs) >= 20:
                raise HTTPException(429, 'Too many recent investigations. Try again in a few minutes.')
            job_id = uuid.uuid4().hex
            anchor = _moment(request.at, 'Selected object', 'anchor', box=request.box)
            result = {'id': job_id, 'status': 'running', 'segments': [anchor], 'links': [], 'gaps': [],
                      'poll_url': f'/house/api/investigations/{job_id}'}
            self.jobs[job_id] = resident_id, time.monotonic() + LIFETIME, result
            self.active = job_id
            threading.Thread(target=self._run, args=(job_id, result, anchor), name='house-investigation', daemon=True).start()
            return result

    def _run(self, job_id, result, anchor):
        from .config import monitoring_areas

        try:
            try:
                os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 15)
            except (AttributeError, OSError):
                pass
            store = self.house.store
            details = _scan(self.house.footage, anchor, store.root / 'journal.db', monitoring_areas(store.settings()),
                            deadline=time.monotonic() + SEARCH_SECONDS)
            result = result | details | {'status': 'complete'}
        except LookupError as error:
            result = result | {'status': 'unavailable', 'message': str(error)}
        except (ImportError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            log.exception('Could not search retained household footage')
            result = result | {'status': 'unavailable', 'message': 'Could not search this recording. Try another frame.'}
        finally:
            with self.lock:
                owner, _, _ = self.jobs[job_id]
                if result['status'] == 'running':
                    result = result | {'status': 'unavailable', 'message': 'Could not complete this search.'}
                self.jobs[job_id] = owner, time.monotonic() + LIFETIME, result
                self.active = None

    def get(self, resident_id, job_id):
        with self.lock:
            self._prune()
            entry = self.jobs.get(job_id)
            if not entry or entry[0] != resident_id:
                raise HTTPException(404, 'This investigation is no longer available. Start another from Footage.')
            return entry[2]


def install(router: APIRouter, house):
    jobs = Investigations(house)

    @router.post('/api/investigations', status_code=202)
    def investigate(body: InvestigationRequest, resident=Depends(house.resident)):
        result = jobs.start(resident['id'], body)
        return JSONResponse(result, status_code=202, headers={'Retry-After': '2', 'Location': result['poll_url']})

    @router.get('/api/investigations/{job_id}')
    def investigation(job_id: str, resident=Depends(house.resident)):
        result = jobs.get(resident['id'], job_id)
        return JSONResponse(result, headers={'Retry-After': '2'} if result['status'] == 'running' else {})
