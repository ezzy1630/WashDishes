"""Follow an unseen departure in retained video. A last sighting never establishes washing or use."""
from __future__ import annotations

import io
import json
import math
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from .evidence_claims import valid_camera_box
from .inventory import APPEARANCE_DISTANCE, area_for
from .media import atomic_write
from .process_lock import process_lock
from .putdown import decoded_photos, samples
from .recordings import retained_segments
from .store import parse_stamp, stamp
from .vision import box_iou, refuse_on_mac

MAX_WINDOW = 20 * 60
TRACK_SECONDS = 30
SEQUENCE = re.compile(r'(\d+)-(\d+)\.ts')


def departure_window(segments, box, last_seen, first_missing, checked, deadline):
    """Locate the change on native keyframes before decoding full images for tracking."""
    import numpy as np

    if not last_seen <= first_missing <= checked or not 0 < first_missing - last_seen <= MAX_WINDOW:
        return None
    # Missing is confirmed after a grace period. Scanning that entire period can
    # cost minutes and can mistake a subsequent occupant for the original move.
    start = last_seen - 4
    end = min(checked, first_missing + 5)
    observations = {}
    for segment in segments:
        if segment[1] < start or segment[0] > end:
            continue
        if time.monotonic() >= deadline:
            raise TimeoutError('Departure search timed out')
        for capture in samples(segment, box, deadline=deadline):
            if start <= capture.at <= end:
                observations.setdefault(capture.at, capture.patch)
    captured = sorted(observations.items())
    if (len(captured) < 6 or captured[0][0] > last_seen + 1
            or captured[-1][0] < first_missing - 1):
        return None
    # The majority of the first/last three matching captures must represent two different views.
    start = np.median([item[1] for item in captured[:3]], axis=0)
    end = np.median([item[1] for item in captured[-3:]], axis=0)
    if float(np.abs(start - end).mean()) < APPEARANCE_DISTANCE:
        return None
    last_present = None
    absent = []
    for at, patch in captured:
        first = float(np.abs(patch - start).mean())
        final = float(np.abs(patch - end).mean())
        if first < APPEARANCE_DISTANCE and first + .12 < final:
            last_present = at
            absent.clear()
        elif final < APPEARANCE_DISTANCE and final + .12 < first:
            absent.append(at)
    if last_present is None or len(absent) < 2 or absent[0] - last_present > TRACK_SECONDS:
        return None
    # At a coarse sampling boundary a person can already be holding the item.
    # Start one earlier sample on the same appearance, preserving real camera time.
    prior = [at for at, patch in captured if 0 < last_present - at <= 4
             and float(np.abs(patch - start).mean()) < APPEARANCE_DISTANCE]
    return max(prior, default=last_present), last_present, absent[0]


def forward_pictures(segments, start, deadline):
    """Stop at missing files, recording restarts, missing frames, or a changed clock."""
    last_at = None
    last_file = None
    for segment in segments:
        begin, end, path = segment
        if end <= start:
            continue
        if begin >= start + TRACK_SECONDS:
            break
        match = SEQUENCE.fullmatch(path.name)
        if not match or (last_file and (last_file[1] != match[1] or int(last_file[2]) + 1 != int(match[2]))):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError('Recorded transfer decode timed out')
        pictures = decoded_photos(segment, fps=4, t0=start, t1=start + TRACK_SECONDS, deadline=deadline)
        if not pictures:
            return
        crossed_file = last_file is not None
        for at, jpeg in pictures:
            if last_at is not None and at <= last_at:
                continue
            gap_limit = 1 if crossed_file else .51
            if (last_at is None and at - start > 1) or (last_at is not None and at - last_at > gap_limit):
                return
            yield at, jpeg, path.name
            last_at = at
            crossed_file = False
        last_file = match


class MaskTracker:
    def __init__(self, model_dir, device):
        refuse_on_mac()
        import torch
        from transformers import Sam2VideoModel, Sam2VideoProcessor

        self.device = device or ('cuda' if torch.cuda.is_available() else 'cpu')
        self.model = Sam2VideoModel.from_pretrained(model_dir, local_files_only=True).to(self.device).eval()
        self.processor = Sam2VideoProcessor.from_pretrained(model_dir, local_files_only=True)

    def observe(self, pictures, box):
        import numpy as np
        import torch
        from PIL import Image

        session = self.processor.init_video_session(inference_device=self.device, inference_state_device='cpu',
                                                    video_storage_device='cpu')
        size = None
        with torch.inference_mode():
            for index, (at, jpeg, name) in enumerate(pictures):
                with Image.open(io.BytesIO(jpeg)) as source:
                    if size is not None and size != source.size:
                        return
                    image = source.convert('RGB')
                size = image.size
                inputs = self.processor(images=image, return_tensors='pt').to(self.device)
                if index == 0:
                    w, h = size
                    x, y, bw, bh = box
                    self.processor.add_inputs_to_inference_session(session, frame_idx=0, obj_ids=1,
                        input_boxes=[[[x*w, y*h, (x+bw)*w, (y+bh)*h]]], original_size=(h, w))
                result = self.model(inference_session=session, frame=inputs.pixel_values[0])
                score = result.object_score_logits.float().item()
                mask = result.pred_masks[0, 0].float().cpu().numpy() > 0
                ys, xs = np.where(mask)
                if not math.isfinite(score) or score <= 0 or len(xs) < 4:
                    return
                h, w = mask.shape
                observed = [float(xs.min()/w), float(ys.min()/h), float((xs.max()-xs.min()+1)/w),
                            float((ys.max()-ys.min()+1)/h)]
                yield at, observed, jpeg, name


def follow(observations, box, areas, origin):
    """Return only the uninterrupted prefix; a later reacquisition is a different hypothesis."""
    seen = []
    latest = {}
    for at, current, jpeg, name in observations:
        if not valid_camera_box(current):
            break
        area = area_for(current, areas)
        area_id = area['id'] if area else None
        if not seen:
            if box_iou(box, current) < .45 or area_id != origin:
                break
        else:
            prior = seen[-1]
            elapsed = at - prior['at']
            a, b = prior['box'], current
            distance = math.hypot(a[0]+a[2]/2-b[0]-b[2]/2, a[1]+a[3]/2-b[1]-b[3]/2)
            if not 0 < elapsed <= 1 or distance > max(*a[2:], *b[2:]) * 1.5:
                break
        row = {'at': at, 'box': current, 'area': area_id, 'segment': name}
        seen.append(row)
        if area:
            latest[area_id] = jpeg
    # A path across another zone is not a set-down. Report exactly the last observed position.
    tail = seen[-1] if seen else None
    sink = next((a for a in areas if tail and a['id'] == tail['area'] and a['role'] == 'sink'), None)
    if (sink is None or sink['id'] == origin or len(seen) < 4 or seen[-2]['area'] != sink['id']
            or math.dist([box[0], box[1]], tail['box'][:2]) < max(box[2:])):
        return {'status': 'unresolved', 'frames': seen}, None
    return {'status': 'last_seen_at_sink', 'last_seen': tail, 'frames': seen}, latest[sink['id']]


def pending_transfers(store, segments=None):
    if segments is None:
        segments = retained_segments(store.root/'buffer')
    if not segments:
        return []
    with store.lock:
        events = store.conn.execute("""
            SELECT e.id,e.obligation_id,e.data FROM events e JOIN obligations o ON o.id=e.obligation_id
            WHERE e.event='dish_picked_up' AND e.created_at>=? AND json_extract(e.data,'$.checked_at')<=?
              AND json_type(e.data,'$.areas')='array' AND o.archived_at IS NULL
            ORDER BY e.id
        """, (stamp(datetime.fromtimestamp(segments[0][0], timezone.utc)),
              stamp(datetime.fromtimestamp(segments[-1][1], timezone.utc)))).fetchall()
    return [event for event in events if not (store.root/'transfer-reviews'/str(event['id'])).exists()]


def review_transfers(store, model_dir, device=None, *, limit=4, require_exclusive=None):
    """Evaluate bounded disappearance windows from the recorder, using its original calibration."""
    segments = retained_segments(store.root/'buffer')
    parent = store.root/'transfer-reviews'
    parent.mkdir(exist_ok=True, mode=0o700)
    tracker = None
    result = []
    with process_lock(store.root, 'transfer-reviews'):
        # Packets are useful for as long as their source footage is retained.
        for path in parent.iterdir():
            receipt = path/'review.json'
            if path.name.isdecimal() and not path.is_symlink() and receipt.is_file():
                try:
                    data = json.loads(receipt.read_text())
                    if not segments or data['checked_at'] < segments[0][0]:
                        shutil.rmtree(path)
                except FileNotFoundError:
                    continue
        for event in pending_transfers(store, segments):
            target = parent/str(event['id'])
            info = json.loads(event['data'])
            areas, box = info['areas'], info['box']
            checked = parse_stamp(info['checked_at']).timestamp()
            if not valid_camera_box(box):
                continue
            last = parse_stamp(info['last_seen_at']).timestamp()
            deadline = time.monotonic() + 120
            missing = parse_stamp(info['first_missing_at']).timestamp()
            data, jpeg = {'status': 'unresolved', 'frames': []}, None
            seed = None
            try:
                window = departure_window(segments, box, last, missing, checked, deadline)
                if window is not None:
                    seed, present, absent = window
                    if tracker is None:
                        if require_exclusive is not None and device != 'cpu':
                            require_exclusive()
                        tracker = MaskTracker(model_dir, device)
                    def track(at):
                        pictures = forward_pictures(segments, at, time.monotonic() + 120)
                        return follow(tracker.observe(pictures, box), box, areas, info['area_id'])

                    data, jpeg = track(seed)
                    if (not jpeg and 6 <= absent - present <= TRACK_SECONDS
                            and all(frame['area'] == info['area_id'] for frame in data['frames'])):
                        # A second object can emerge from an occlusion. Keep that
                        # observation apart from the uninterrupted track of the original item.
                        resume = (present + absent) / 2
                        possible, candidate = track(resume)
                        if candidate:
                            data.update(status='possible_sink_transfer', possible=possible, resumed_at=resume)
                            jpeg = candidate
                    starts = {path.name: begin for begin, _, path in segments}
                    for frame in [*data['frames'], *data.get('possible', {}).get('frames', [])]:
                        frame['offset'] = frame['at'] - starts[frame['segment']]
                    data.update(last_matching_at=present, first_changed_at=absent)
            except TimeoutError as error:
                # This job pauses the camera's detection, so a dish that outran its time is settled
                # here. Leaving it pending made every later run stop at the same dish.
                data, jpeg = {'status': 'unresolved', 'frames': [], 'reason': str(error)}, None
            data.update(obligation_id=event['obligation_id'], event_id=event['id'], checked_at=checked,
                        origin=info['area_id'], seed_at=seed)
            with TemporaryDirectory(dir=parent) as stage:
                folder = Path(stage)/'packet'
                folder.mkdir(mode=0o700)
                if jpeg:
                    atomic_write(folder/'last-seen.jpg', jpeg)
                atomic_write(folder/'review.json', json.dumps(data).encode())
                folder.rename(target)
            result.append({'dish': event['obligation_id'], 'status': data['status'], 'packet': str(target)})
            if len(result) >= limit:
                break
    return result
