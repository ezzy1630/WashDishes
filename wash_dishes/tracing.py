"""Bounded CPU-only searches of retained video for activity near a current dish.

A regional scene change is a review candidate, never an object match or an owner.
Search snapshots are temporary; keeping a candidate copies it into incident evidence.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .media import atomic_write
from .process_lock import process_lock
from .store import parse_stamp, stamp, utcnow

MAX_SAMPLES = 360
MAX_CANDIDATES = 12
CACHE_BYTES = 256_000_000


def region_signature(jpeg: bytes, box: list[float]):
    import cv2
    import numpy as np
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError("A retained video frame could not be decoded.")
    height, width = image.shape
    x, y, w, h = box
    crop = image[int(y * height):math.ceil((y + h) * height), int(x * width):math.ceil((x + w) * width)]
    small = cv2.resize(crop, (120, 80), interpolation=cv2.INTER_AREA).astype(np.float32)
    return small / (float(np.median(small)) + 1)


def change_score(before, after) -> float:
    import numpy as np
    return float(np.mean(np.abs(after - before) > .18))


class TraceSearch:
    def __init__(self, root, store, media, dataset):
        self.root = Path(root) / "traces"
        self.store, self.media, self.dataset = store, media, dataset
        self.lock = process_lock(Path(root), "traces")
        self.clip_lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread = None

    def _path(self, job_id: str) -> Path:
        if len(job_id) != 32 or any(c not in '0123456789abcdef' for c in job_id):
            raise ValueError("Unknown footage search.")
        return self.root / job_id

    def _write(self, job: dict) -> None:
        atomic_write(self._path(job['id']) / 'job.json', json.dumps(job).encode())

    def get(self, job_id: str) -> dict:
        path = self._path(job_id) / 'job.json'
        with self.lock:
            if not path.is_file():
                raise LookupError("Footage search expired or was not found. Start a new search from Live.")
            return json.loads(path.read_text())

    def recent(self, limit: int | None = 12) -> list[dict]:
        with self.lock:
            paths = sorted(self.root.glob('*/job.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
            return [json.loads(p.read_text()) for p in paths]

    def create(self, frame_id: str, area_id: str, hours: float, obligation_id: int | None = None) -> dict:
        frame = self.dataset.item(frame_id)
        area = next((a for a in frame.get('capture', {}).get('areas', []) if a['id'] == area_id), None)
        if area is None:
            raise ValueError("Choose an area on a frozen live frame before searching.")
        if obligation_id is not None:
            allowed = {d.get('obligation_id') for d in frame['capture'].get('detections', []) if d.get('area_id') == area_id}
            if obligation_id not in allowed:
                raise ValueError("This record was not linked to a dish in the selected area at capture time.")
            self.store.obligation(obligation_id)
        with self.lock:
            active = next((j for j in self.recent() if j['status'] in ('queued', 'running')), None)
            if active:
                if (active['frame_id'], active['area']['id'], active['obligation_id']) == (frame_id, area_id, obligation_id):
                    return active
                raise ValueError("Another footage search is running. Open it below or wait for it to finish.")
            job_id = uuid.uuid4().hex
            folder = self._path(job_id)
            folder.mkdir(parents=True, mode=0o700)
            atomic_write(folder / 'anchor.jpg', self.dataset.image(frame_id).read_bytes())
            end = parse_stamp(frame['created_at'])
            job = {'id': job_id, 'frame_id': frame_id, 'area': area, 'obligation_id': obligation_id,
                   'created_at': stamp(), 'from': stamp(end - timedelta(hours=hours)), 'to': stamp(end),
                   'status': 'queued', 'message': 'Waiting to search retained footage.', 'candidates': [], 'coverage': {}}
            self._write(job)
            return job

    def start(self):
        self.stopped.clear()
        with self.lock:
            for job in self.recent():
                if job['status'] == 'running':
                    job.update(status='queued', message='Resuming after restart.')
                    self._write(job)
        self.thread = threading.Thread(target=self._worker, name='footage-search', daemon=True)
        self.thread.start()

    def enqueue_missing(self, sequences) -> dict | None:
        """At most one bounded look-back; never turn scene changes into ownership."""
        from .config import monitoring_areas
        with self.lock:
            jobs = self.recent(limit=None)
            if any(j['status'] in ('queued', 'running') for j in jobs):
                return None
            seen = {j['obligation_id'] for j in jobs}
            settings = self.store.settings()
            cutoff = utcnow() - timedelta(hours=min(settings['buffer_hours'], 2))
            for item in self.store.obligations():
                if item['id'] in seen or item['lifecycle'] != 'open' or parse_stamp(item['created_at']) < cutoff:
                    continue
                if any(e['event'] == 'automatic_lookback_queued' for e in self.store.obligation(item['id'])['events']):
                    continue
                try:
                    if sequences.get(item['id'])['complete']:
                        continue
                except LookupError:
                    pass
                area = next((a for a in monitoring_areas(settings) if a['name'] == item['location']), None)
                photo = next((e for e in item['evidence'] if e['kind'] == 'snapshot' and not e['expired']
                              and e['capture'].get('stage') == 'leaving'), None)
                if not area or not photo:
                    continue
                source = self.media.safe_path(self.store.evidence(photo['id'])['filename'])
                if not source.is_file():
                    continue
                job_id = uuid.uuid4().hex
                folder = self._path(job_id)
                folder.mkdir(parents=True, mode=0o700)
                atomic_write(folder / 'anchor.jpg', source.read_bytes())
                end = parse_stamp(photo['created_at'])
                job = {'id': job_id, 'frame_id': None, 'anchor_evidence_id': photo['id'], 'automatic': True,
                       'area': area, 'obligation_id': item['id'], 'created_at': stamp(),
                       'from': stamp(end - timedelta(minutes=30)), 'to': stamp(end),
                       'status': 'queued', 'message': 'Automatically searching for the missing earlier activity.',
                       'candidates': [], 'coverage': {}}
                self._write(job)
                self.store.event('automatic_lookback_queued', 'Bounded earlier-footage search queued; candidates require review', item['id'])
                return job
        return None

    def stop(self):
        self.stopped.set()
        if self.thread:
            self.thread.join(timeout=15)

    def _worker(self):
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 15)
        except (AttributeError, OSError):
            pass
        while not self.stopped.wait(1):
            queued = next((j for j in self.recent() if j['status'] == 'queued'), None)
            if queued:
                self.run(queued['id'])
            self.cleanup()

    def _frame(self, path: Path) -> bytes:
        # Seeking to zero in a reset-timestamp MPEG-TS can silently produce no
        # frame despite exit 0. Decode its first available keyframe sequentially.
        result = subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-threads', '1', '-filter_threads', '1', '-i', str(path),
                                 '-frames:v', '1', '-vf', 'scale=1280:-2', '-threads', '1', '-q:v', '3', '-f', 'image2pipe', '-vcodec', 'mjpeg', 'pipe:1'],
                                capture_output=True, timeout=8)
        return result.stdout if result.returncode == 0 and result.stdout.startswith(b'\xff\xd8') else b''

    def run(self, job_id: str):
        job = self.get(job_id)
        job.update(status='running', message='Scanning changes in the selected area. Live detection keeps running.')
        with self.lock:
            self._write(job)
        try:
            start, end = parse_stamp(job['from']).timestamp(), parse_stamp(job['to']).timestamp()
            complete = sorted((p for p in self.media.buffer.glob('*.ts') if not p.is_symlink()), key=lambda p: p.stat().st_mtime)[:-1]
            segments = [(p, p.stat().st_mtime) for p in complete if start <= p.stat().st_mtime <= end]
            job['coverage'] = {'segments': len(segments), 'sampled': 0, 'unreadable': 0,
                               'from': stamp(datetime.fromtimestamp(segments[0][1] - 10, timezone.utc)) if segments else None,
                               'to': stamp(datetime.fromtimestamp(segments[-1][1], timezone.utc)) if segments else None,
                               'timestamp_estimated': True, 'continuous': False}
            # A 24h request may contain only 6h of retained video. Base sampling
            # on the available span so it does not unnecessarily widen clips.
            sample_limit = 48 if job.get('automatic') else MAX_SAMPLES
            interval = max(30, (segments[-1][1] - segments[0][1]) / sample_limit) if segments else 30
            selected, previous_at = [], -math.inf
            for path, at in segments:
                if at - previous_at >= interval:
                    selected.append((path, at))
                    previous_at = at
            # Keep only a small set of distinct visits and their source frames in memory.
            best, previous = [], None
            for index, (path, ended) in enumerate(selected):
                if self.stopped.is_set():
                    return  # Persisted running job resumes on next service start.
                jpeg = self._frame(path)
                if not jpeg:
                    job['coverage']['unreadable'] += 1
                    continue
                at = ended - 10  # Segment completion time; camera overlay is the original time reference.
                sig = region_signature(jpeg, job['area']['box'])
                job['coverage']['sampled'] += 1
                if previous is not None:
                    score = change_score(previous[2], sig)
                    if score >= .025:
                        row = {'score': score, 'before_at': previous[0], 'after_at': at, 'before': previous[1], 'after': jpeg}
                        near = next((b for b in best if abs(b['after_at'] - at) < 120), None)
                        if near is None:
                            best.append(row)
                        elif score > near['score']:
                            best[best.index(near)] = row
                        best = sorted(best, key=lambda b: -b['score'])[:MAX_CANDIDATES]
                previous = at, jpeg, sig
                if index % 20 == 0:
                    job['message'] = f"Scanned {index + 1} of {len(selected)} sampled recordings."
                    with self.lock:
                        self._write(job)
            candidates = []
            for i, row in enumerate(sorted(best, key=lambda b: -b['after_at'])):
                for side in ('before', 'after'):
                    atomic_write(self._path(job_id) / f'{i}-{side}.jpg', row[side])
                candidates.append({'index': i, 'from': stamp(datetime.fromtimestamp(row['before_at'], timezone.utc)),
                                   'to': stamp(datetime.fromtimestamp(row['after_at'], timezone.utc)),
                                   'change': round(row['score'], 3), 'kept': False,
                                   'reason': 'Area changed between sampled views; dish matching and responsibility are unconfirmed.'})
            if segments and not job['coverage']['sampled']:
                raise ValueError("No readable samples.")
            job.update(status='complete', candidates=candidates,
                       message=('No retained recordings cover this window. Earlier use cannot be recovered from this buffer.' if not segments
                                else f"Found {len(candidates)} possible activity windows from {job['coverage']['sampled']} samples. These are review candidates, not matches."))
        except (ImportError, OSError, ValueError, subprocess.SubprocessError):
            job.update(status='failed', message='The retained footage could not be read. Start another search or check local recording storage.')
        with self.lock:
            self._write(job)

    def picture(self, job_id: str, index: int, side: str) -> Path:
        job = self.get(job_id)
        if side not in ('before', 'after', 'anchor') or (side != 'anchor' and not 0 <= index < len(job['candidates'])):
            raise ValueError("Unknown candidate picture.")
        path = self._path(job_id) / ('anchor.jpg' if side == 'anchor' else f'{index}-{side}.jpg')
        if not path.is_file():
            raise LookupError("This search picture expired. Start a new search.")
        return path

    def clip(self, job_id: str, index: int) -> Path:
        job = self.get(job_id)
        if not 0 <= index < len(job['candidates']):
            raise ValueError("Unknown activity candidate.")
        row = job['candidates'][index]
        target = self._path(job_id) / f'{index}.mp4'
        # Clip work must not hold the media lock while FFmpeg runs: inference
        # saves snapshots through that same lock. Short-lived hardlinks survive
        # buffer rotation without copying or pinning the whole search window.
        with self.lock, self.clip_lock:
            job['accessed_at'] = stamp()
            self._write(job)
            if target.is_file():
                return target
            with tempfile.TemporaryDirectory(prefix='.clip-', dir=self._path(job_id)) as temporary:
                staging = Path(temporary)
                with self.media.lock:
                    complete = sorted((p for p in self.media.buffer.glob('*.ts') if not p.is_symlink()), key=lambda p: p.stat().st_mtime)[:-1]
                    start, end = parse_stamp(row['from']).timestamp(), parse_stamp(row['to']).timestamp() + 15
                    if end - start > 180:
                        raise ValueError("This candidate spans more than three minutes. Search a shorter period to review video; its snapshots remain available.")
                    segments = [p for p in complete if start <= p.stat().st_mtime <= end]
                    if not segments:
                        raise LookupError("The original rolling footage expired. Candidate snapshots remain; a clip can no longer be recovered.")
                    times = [p.stat().st_mtime for p in segments]
                    if times[0] > start + 15 or times[-1] < parse_stamp(row['to']).timestamp() or any(b - a > 15 for a, b in zip(times, times[1:])):
                        raise ValueError("This window has missing recordings. A continuous clip is unavailable; review the snapshots instead.")
                    for number, path in enumerate(segments):
                        os.link(path, staging / f'{number:03d}.ts')
                listing = staging / 'segments.concat'
                listing.write_text('\n'.join("file '" + str(p.resolve()).replace("'", "'\\''") + "'" for p in sorted(staging.glob('*.ts'))) + '\n')
                try:
                    exported = staging / 'clip.mp4'
                    subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', str(listing),
                                    '-an', '-c:v', 'copy', '-movflags', '+faststart', '-y', str(exported)], capture_output=True, timeout=20, check=True)
                    os.replace(exported, target)
                    target.chmod(0o600)
                except (OSError, subprocess.SubprocessError):
                    target.unlink(missing_ok=True)
                    raise ValueError("This candidate's video could not be assembled. Review its snapshots instead.") from None
        return target

    def keep(self, job_id: str, index: int) -> dict:
        with self.lock:
            job = self.get(job_id)
            if not 0 <= index < len(job['candidates']):
                raise ValueError("Unknown activity candidate.")
            row = job['candidates'][index]
            if row['kept']:
                return job
            if job['obligation_id'] is None:
                raise ValueError("Select a tracked dish with a record before attaching historical evidence.")
            clip = self.clip(job_id, index)  # Do not claim success if source footage has expired.
            obligation = job['obligation_id']
            for side, at in (('before', row['from']), ('after', row['to'])):
                self.media.save_snapshot(obligation, self.picture(job_id, index, side).read_bytes(),
                                         f"Earlier activity candidate ({side}; recording time estimated); dish match unconfirmed", at=parse_stamp(at))
            evidence_id = uuid.uuid4().hex
            destination = self.media.safe_path(evidence_id + '.mp4')
            shutil.copyfile(clip, destination)
            destination.chmod(0o600)
            self.store.add_evidence(obligation, evidence_id, destination.name, 'clip', 'Earlier activity candidate; dish match and responsibility unconfirmed', at=parse_stamp(row['to']))
            row.update(kept=True, evidence_id=evidence_id)
            self.store.event('earlier_activity_kept', 'Historical candidate saved for review; no owner or deposit time assigned', obligation)
            self._write(job)
            return job

    def cleanup(self):
        with self.lock:
            jobs = self.recent(limit=None)
            used = sum(p.stat().st_size for p in self.root.rglob('*') if p.is_file())
            for job in reversed(jobs):
                if job['status'] in ('queued', 'running'):
                    continue
                if job.get('accessed_at') and parse_stamp(job['accessed_at']) > utcnow() - timedelta(minutes=1):
                    continue  # Let FileResponse open a clip before cache reclamation.
                if len(jobs) <= 8 and used <= CACHE_BYTES and parse_stamp(job['created_at']) > utcnow() - timedelta(days=7):
                    continue
                folder = self._path(job['id'])
                size = sum(p.stat().st_size for p in folder.rglob('*') if p.is_file())
                shutil.rmtree(folder)
                used -= size
                jobs.remove(job)


def recorded_detections(path: Path):
    """Read-only journal access for historical searches, including when analysis is stopped."""
    import sqlite3
    from contextlib import closing

    return closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.25))


def recorded_frames(connection, start: float, end: float):
    for at, detections in connection.execute(
        'SELECT at,detections FROM frames WHERE at BETWEEN ? AND ? ORDER BY at', (start, end)
    ):
        yield {'at': at, 'detections': json.loads(detections)}


def retained_segments(buffer: Path):
    """Conservative bounds for closed recorder segments, with write gaps left open."""
    entries = []
    for path in buffer.glob('*.ts'):
        try:
            if not path.is_symlink() and path.is_file():
                entries.append((path.stat().st_mtime, path))
        except FileNotFoundError:
            continue
    entries.sort()
    return [(max(end - 10, entries[i - 1][0]) if i else end - 10, end, path)
            for i, (end, path) in enumerate(entries[:-1])]


def recording_gaps(segments, start: float, end: float, *, tolerance: float = 2.0) -> list[dict]:
    gaps, cursor = [], start
    for first, last, _ in segments:
        if last <= cursor:
            continue
        if first >= end:
            break
        if first - cursor > tolerance:
            gaps.append({'start': cursor, 'end': first, 'kind': 'recording_gap'})
        cursor = max(cursor, last)
    if end - cursor > tolerance:
        gaps.append({'start': cursor, 'end': end, 'kind': 'recording_gap'})
    return gaps


def recorded_photos(segments, times, *, deadline: float) -> dict:
    """Group requested pictures by segment and keep their estimated source clocks."""
    from bisect import bisect_left

    from .putdown import decoded_photos

    ends = [s[1] for s in segments]
    groups: dict[int, list] = {}
    for at in times:
        i = bisect_left(ends, at)
        if i < len(ends) and segments[i][0] <= at:
            groups.setdefault(i, []).append(at)
    result = {}
    for i, wanted in groups.items():
        if time.monotonic() >= deadline:
            break
        photos = decoded_photos(segments[i], sample_times=wanted, deadline=min(deadline, time.monotonic() + 5))
        for at in wanted:
            nearest = min(photos, key=lambda p: abs(p[0] - at), default=None)
            if nearest and abs(nearest[0] - at) <= .6:
                result[at] = nearest
    return result


class ObjectAppearance:
    """Compare a drawn box at several scales anywhere in the same camera view."""

    def __init__(self, jpeg: bytes, box: list[float]):
        import cv2

        image = self._frame(jpeg)
        h, w = image.shape
        x, y, bw, bh = box
        self.box = box
        self.patch = image[int(y*h):math.ceil((y+bh)*h), int(x*w):math.ceil((x+bw)*w)]
        self.templates = []
        if min(self.patch.shape) >= 7 and float(self.patch.std()) >= 3:
            for scale in (.5, .7, 1, 1.4, 1.8):
                tw, th = round(self.patch.shape[1] * scale), round(self.patch.shape[0] * scale)
                if 6 <= tw < w and 6 <= th < h:
                    self.templates.append(cv2.resize(self.patch, (tw, th)))
        # Textureless or undersized selections offer no reliable re-identification.
        self.usable = bool(self.templates)

    @staticmethod
    def _frame(jpeg):
        import cv2
        import numpy as np

        image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise ValueError('A recorded frame could not be decoded.')
        h, w = image.shape
        if w > 960:
            image = cv2.resize(image, (960, round(h * 960 / w)), interpolation=cv2.INTER_AREA)
        # Remove broad exposure changes while preserving rims, handles and texture.
        return image.astype(np.float32) - cv2.GaussianBlur(image, (0, 0), 2).astype(np.float32)

    def candidates(self, jpeg: bytes) -> list[dict]:
        import cv2

        from .vision import box_iou

        image = self._frame(jpeg)
        height, width = image.shape
        peaks = []
        for template in self.templates:
            h, w = template.shape
            if h > height or w > width:
                continue
            scores = cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED)
            for _ in range(2):
                _, score, _, (x, y) = cv2.minMaxLoc(scores)
                if score < .43:
                    break
                peaks.append({'box': [x / width, y / height, w / width, h / height], 'similarity': round(score, 3)})
                scores[max(0, y-h//2):y+h//2+1, max(0, x-w//2):x+w//2+1] = -1
        distinct = []
        for match in sorted(peaks, key=lambda p: p['similarity'], reverse=True):
            if all(box_iou(match['box'], p['box']) < .28 for p in distinct):
                distinct.append(match)
                if len(distinct) == 2:
                    break
        return distinct


def follow_object(before: bytes, after: bytes, box: list[float]) -> list[float] | None:
    """Short motion link. Require an agreeing group of features tracked both ways."""
    import cv2
    import numpy as np

    start, end = (np.clip(ObjectAppearance._frame(jpeg) + 128, 0, 255).astype(np.uint8)
                  for jpeg in (before, after))
    if start.shape != end.shape:
        return None
    h, w = start.shape
    x, y, bw, bh = box
    mask = np.zeros((h, w), np.uint8)
    mask[round((y + .08*bh)*h):round((y + .92*bh)*h),
         round((x + .08*bw)*w):round((x + .92*bw)*w)] = 255
    points = cv2.goodFeaturesToTrack(start, maxCorners=45, qualityLevel=.025, minDistance=3, mask=mask)
    if points is None or len(points) < 8:
        return None
    options = {'winSize': (23, 23), 'maxLevel': 3}
    forward, seen, _ = cv2.calcOpticalFlowPyrLK(start, end, points, None, **options)
    if forward is None:
        return None
    reverse, returned, _ = cv2.calcOpticalFlowPyrLK(end, start, forward, None, **options)
    if reverse is None:
        return None
    valid = (seen.ravel() != 0) & (returned.ravel() != 0) & (np.linalg.norm(points - reverse, axis=2).ravel() <= 1.4)
    if valid.sum() < 8:
        return None
    transform, agreeing = cv2.estimateAffinePartial2D(points[valid], forward[valid], ransacReprojThreshold=2)
    if transform is None or agreeing.sum() < max(8, .75 * len(points)):
        return None
    corners = np.float32([[[x*w, y*h], [(x+bw)*w, y*h], [x*w, (y+bh)*h], [(x+bw)*w, (y+bh)*h]]])
    projected = cv2.transform(corners, transform)[0] / [w, h]
    left, top = projected.min(axis=0)
    right, bottom = projected.max(axis=0)
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1
            and .75 <= (right-left)/bw <= 1.4 and .75 <= (bottom-top)/bh <= 1.4
            and math.hypot(left-x, top-y) < .16):
        return None
    return [float(v) for v in (left, top, right - left, bottom - top)]


def alternate_times(connection, box: list[float], start: float, end: float, *, require_journal_gap: bool = False):
    """Schedule clear Before, contact, and After views from an earlier journal window."""
    from .proof_checks import _body, _coverage
    from .putdown import JOURNAL_SAMPLE_GAP, _matches, _reach

    clear, contact, episodes = [], [], []
    previous_at = None
    for frame in recorded_frames(connection, start - 120, end + 8):
        at, detections = frame['at'], frame['detections']
        # Cap dense decoding at 30 seconds per episode.
        gap = ((previous_at, at) if require_journal_gap and clear and previous_at == clear[-1]
               and JOURNAL_SAMPLE_GAP < at - previous_at <= 30 else None)
        previous_at = at
        present = any(_matches(d, box, None) for d in detections)
        people = [d for d in detections if d['kind'] == 'person' and d['score'] >= .3]
        near = [d for d in people if _reach(box, d['box']) <= .10]
        covered = any(_coverage(box, _body(d['box'])) > .3 for d in people)
        if not present and not near and not covered:
            clear.append(at)
            continue
        if len(near) == 1 and not covered:
            contact.append(at)
        if present and not near and start <= at < end:
            before = next((t for t in reversed(clear) if 5 <= at - t <= 120), None)
            touches = [t for t in contact[-120:] if at - 20 <= t < at and before is not None and t > before]
            if require_journal_gap and (gap is None or touches):
                continue
            if before is not None and (not episodes or at - episodes[-1][0] > 25):
                episodes.append((at, before, touches, gap))
    # Spread the bounded decoding over the window so a busy sink cannot use the entire budget.
    from .story_use import scan_order

    for i in scan_order(len(episodes))[:5]:
        left_at, before_at, touches, gap = episodes[i]
        putting_times = touches[-4:] or ([] if gap else [left_at - 1])
        # Try the nearest clear view and older clear views from the same interval.
        before_times = [before_at]
        for age in (12, 30, 60):
            earlier = next((t for t in reversed(clear) if left_at - 120 <= t <= before_at - age), None)
            if earlier is not None:
                before_times.append(earlier)
        yield left_at, before_times, putting_times, gap if not touches else None


def _arrival_during_journal_gap(segments, gap, box, left, *, deadline):
    """Find stable before views and a contact window missed by the journal."""
    from .proof_checks import Thresholds, _crop, _image, crop_change
    from .putdown import decoded_photos

    start, end = gap
    # A journal blind spot is recoverable only when the intervening video exists.
    if recording_gaps(segments, start, end):
        return [], []
    reference = _crop(_image(left['jpeg']), box)
    minimum_change = Thresholds().before_change
    frames = []
    for segment in segments:
        if segment[1] <= start:
            continue
        if segment[0] >= end or time.monotonic() >= deadline:
            break
        frames.extend(decoded_photos(segment, fps=4, t0=start, t1=end, deadline=deadline))
    if not frames or frames[-1][0] < end - 1:
        return [], []
    # Walk back from the settled dish, never from the first detection alone.
    # Stop at a different look or an undecodable stretch. The exact-frame
    # ProofChecker still judges the actor, Before, and later dish identity.
    settled = left['at']
    changed = False
    for at, jpeg in reversed(frames):
        if at >= settled:
            continue
        if settled - at > 1:
            return [], []
        if crop_change(_crop(_image(jpeg), box), reference) >= minimum_change:
            changed = True
            break
        settled = at
    if not changed or left['at'] - settled < .5:
        return [], []
    contact = [{'at': at, 'jpeg': jpeg} for at, jpeg in frames if settled - 2 <= at <= settled + .5]
    # Journal timestamps can land on a moving person. Offer a few other steady
    # views from before the release so the checker can test them for occlusion.
    before = []
    earlier = [(at, jpeg) for at, jpeg in frames if at <= settled - 5]
    for (prev_at, prev), (at, jpeg) in zip(reversed(earlier[:-1]), reversed(earlier[1:])):
        if time.monotonic() >= deadline or len(before) == 3:
            break
        if at - prev_at > .5 or before and before[-1]['at'] - at < 3:
            continue
        patch = _crop(_image(jpeg), box)
        if (crop_change(patch, reference) >= minimum_change
                and crop_change(patch, _crop(_image(prev), box)) < minimum_change):
            before.append({'at': at, 'jpeg': jpeg})
    return before, contact


def alternate_arrival(connection, segments, box: list[float], start: float, end: float, *, deadline: float,
                      require_journal_gap: bool = False):
    """Decode independent proposals, to be judged by the existing exact-frame checker."""
    from .proof_checks import Thresholds, _crop, _image, crop_change

    minimum_change = Thresholds().before_change
    for left_at, before_times, putting_times, gap in alternate_times(
            connection, box, start, end, require_journal_gap=require_journal_gap):
        if time.monotonic() >= deadline:
            break
        before_times = [at for at in before_times if not recording_gaps(segments, at, left_at)]
        if not before_times:
            continue
        photos = recorded_photos(segments, [left_at, *putting_times, *before_times], deadline=deadline)
        if left_at not in photos:
            continue
        left = dict(zip(('at', 'jpeg'), photos[left_at]))
        left_patch = _crop(_image(left['jpeg']), box)
        candidates = [dict(zip(('at', 'jpeg'), photos[t])) for t in putting_times if t in photos and photos[t][0] < left['at']]
        before_frames = [dict(zip(('at', 'jpeg'), photos[t])) for t in dict.fromkeys(before_times) if t in photos]
        if gap:
            earlier, candidates = _arrival_during_journal_gap(segments, gap, box, left, deadline=deadline)
            before_frames = earlier + before_frames
        if not candidates:
            continue
        for before in before_frames:
            if not before['at'] < candidates[0]['at'] < left['at']:
                continue
            if crop_change(_crop(_image(before['jpeg']), box), left_patch) < minimum_change:
                continue
            yield {'method': 'earlier_clear_sighting', 'before': before,
                   'putting': candidates[0], 'left': left, 'candidates': candidates}
