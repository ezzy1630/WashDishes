"""Review sampled appearance at a checked dish location in private retained footage."""

from __future__ import annotations

import json
import math
import time
from collections import deque
from datetime import datetime
from hashlib import blake2s
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw

from .proof_checks import _box, _crop, _image, colour_similarity, crop_change
from .putdown import decoded_photos
from .recordings import retained_segments
from .tracing import recording_gaps

FPS = 2
WINDOW_SECONDS = 2
MAX_WINDOWS = 32
DECODE_SECONDS = 35
# Match the existing proof review's visual comparison for operator triage.
MIN_COLOUR = .38
MAX_CHANGE = .30
PACIFIC = ZoneInfo("America/Los_Angeles")


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid_box(value):
    return (
        isinstance(value, (list, tuple)) and len(value) == 4 and all(map(_number, value))
        and value[0] < 1 and value[1] < 1 and _box(value)
    )


def _appearance(ref, patch):
    change, colour = crop_change(ref, patch), colour_similarity(ref, patch)
    return {
        "state": "changed_or_obscured" if change > MAX_CHANGE or colour < MIN_COLOUR else "reference_like",
        "pixel_change": round(change, 3),
        "colour_overlap": round(colour, 3),
    }


def _thumbnail(image, box):
    x, y, w, h = box
    margin = .3
    x0, y0 = max(0, x - margin * w), max(0, y - margin * h)
    x1, y1 = min(1, x + (1 + margin) * w), min(1, y + (1 + margin) * h)
    photo = Image.fromarray(_crop(image, (x0, y0, x1 - x0, y1 - y0))[:, :, ::-1])
    photo.thumbnail((174, 111))
    return photo


def _contact(output, endpoints, candidates):
    if not endpoints:
        return
    changed = sorted(
        (item for item in candidates if item[1] == "Change or obstruction"),
        key=lambda item: item[3],
        reverse=True,
    )[:6]
    remaining = sorted((item for item in candidates if item not in changed), key=lambda item: item[0])
    picks = sorted(changed + _spread(remaining, 10 - len(changed)), key=lambda item: item[0])
    panels = [endpoints[0], *picks, endpoints[1]]
    sheet = Image.new("RGB", (720, 144 * math.ceil(len(panels) / 4)), "white")
    draw = ImageDraw.Draw(sheet)
    for i, (at, label, photo, _) in enumerate(panels):
        x, y = (i % 4) * 180, (i // 4) * 144
        draw.text((x + 3, y + 2), label, fill="black")
        draw.text((x + 3, y + 15), datetime.fromtimestamp(at, PACIFIC).strftime("%b %d %H:%M:%S PT"), fill="black")
        sheet.paste(photo, (x + 3, y + 29))
    sheet.save(output / "contact.jpg", quality=85)


def _spread(items, limit):
    if len(items) <= limit:
        return items
    return [items[round(i * (len(items) - 1) / (limit - 1))] for i in range(limit)]


def _window_order(count):
    """Visit the endpoints and fill in the largest gaps if the decoder is slow."""
    if not count:
        return
    yield 0
    if count < 2:
        return
    yield count - 1
    gaps = deque([(0, count - 1)])
    while gaps:
        low, high = gaps.popleft()
        if high - low > 1:
            mid = (low + high) // 2
            yield mid
            gaps.extend(((low, mid), (mid, high)))


def _read_anchor(path):
    if path.is_symlink():
        raise ValueError("checked picture is unavailable")
    return _decode(path.read_bytes())


def _decode(jpeg):
    if not jpeg:
        raise ValueError("empty picture")
    return _image(jpeg)


def _sample_window(segment, start, end, box, left, reference, hashes, deadline):
    indexed_start, indexed_end, path = segment
    result = {
        "segment": path.name, "index_start": indexed_start, "index_end": indexed_end,
        "start": start, "end": end, "samples": [], "status": "budget_exhausted",
    }
    if time.monotonic() >= deadline:
        return result, None
    photos = decoded_photos(segment, fps=FPS, t0=start, t1=end, deadline=min(deadline, time.monotonic() + 4))
    result["status"] = "source_unavailable"
    distinct = []
    previous_at = None
    candidate = None
    for at, jpeg in photos:
        if not start <= at < end:
            continue
        sample = {"at": at, "source_offset_seconds": round(at - indexed_start, 6)}
        result["samples"].append(sample)
        if previous_at is not None and at <= previous_at:
            sample["state"] = "nonincreasing_timestamp"
            continue
        previous_at = at
        digest = blake2s(jpeg, digest_size=16).digest()
        if digest in hashes:
            sample.update(state="repeated_picture", duplicate_of_at=hashes[digest])
            continue
        try:
            image = _decode(jpeg)
        except ValueError:
            sample["state"] = "unreadable_picture"
            continue
        if image.shape != left.shape:
            sample["state"] = "frame_size_changed"
            continue
        hashes[digest] = at
        sample.update(_appearance(reference, _crop(image, box)))
        changed = sample["state"] == "changed_or_obscured"
        strength = max(sample["pixel_change"] / MAX_CHANGE, (1 - sample["colour_overlap"]) / (1 - MIN_COLOUR))
        distinct.append(at)
        if candidate is None or strength > candidate[3]:
            label = "Change or obstruction" if changed else "Similar crop"
            candidate = at, label, _thumbnail(image, box), strength
    if distinct:
        result.update(status="sampled", first_distinct_at=distinct[0], last_distinct_at=distinct[-1])
    return result, candidate


def _review(buffer, folder, data, result, source_index):
    start, end = data.get("left_at"), data.get("late_at")
    box, late_box = data.get("box"), data.get("late_box")
    if not (_number(start) and _number(end) and 0 <= start < end < 253402000000):
        result["reason"] = "Missing or invalid checked times"
        return [], []
    result.update(interval={"start": start, "end": end}, largest_unobserved_seconds=round(end - start, 3))
    if not _valid_box(box) or (late_box is not None and not _valid_box(late_box)):
        result["reason"] = "Missing or invalid dish coordinates"
        return [], []
    late_box = late_box if late_box is not None else box
    result.update(left_box=box, late_box=late_box)
    try:
        left, late = (_read_anchor(folder / f"{panel}.jpg") for panel in ("left", "late"))
    except (OSError, ValueError):
        result["reason"] = "Checked picture unavailable"
        return [], []

    ref = _crop(left, box)
    endpoints = [(start, "Checked left", _thumbnail(left, box), 0),
                 (end, "Checked late", _thumbnail(late, late_box), 0)]
    result["endpoints"] = _appearance(ref, _crop(late, late_box))
    if list(box) != list(late_box):
        result["endpoints"]["at_left_location"] = _appearance(ref, _crop(late, box))

    segments = [s for s in (source_index() if source_index else retained_segments(buffer))
                if s[1] > start and s[0] < end and s[0] < s[1]]
    gaps = recording_gaps(segments, start, end, tolerance=0)
    result.update(recording_index_gaps=gaps, indexed_segments=len(segments),
                  indexed_seconds=round(end - start - sum(g["end"] - g["start"] for g in gaps), 3))
    picks = _spread(segments, MAX_WINDOWS)
    deadline = time.monotonic() + DECODE_SECONDS
    hashes, candidates = {}, []
    for i in _window_order(len(picks)):
        segment = picks[i]
        low, high = max(start, segment[0]), min(end, segment[1])
        mid = (low + high) / 2
        if len(picks) > 1:
            if i == 0:
                mid = low + WINDOW_SECONDS / 2
            elif i == len(picks) - 1:
                mid = high - WINDOW_SECONDS / 2
        window, candidate = _sample_window(segment, max(low, mid - WINDOW_SECONDS / 2),
                                           min(high, mid + WINDOW_SECONDS / 2), box, left, ref, hashes, deadline)
        result["windows"].append(window)
        if candidate is not None:
            candidates.append(candidate)

    result["windows"].sort(key=lambda window: window["start"])
    times = sorted(hashes.values())
    result["distinct_pictures"] = len(times)
    observed = [start, *times, end]
    result["largest_unobserved_seconds"] = round(max(b - a for a, b in zip(observed, observed[1:])), 3)
    if times:
        result["status"] = "sampled"
    else:
        result["reason"] = "No usable retained video pictures"
    return endpoints, candidates


def write_review(buffer: Path, folder: Path, data: dict, output: Path, *, source_index=None) -> dict:
    """Save bounded, timestamped observations. Only the private worker reads this packet."""
    result = {
        "status": "unavailable",
        "identity": "unverified",
        "note": "Crop similarities and changes apply only to the sampled pictures. Changes can reflect "
                "movement, replacement, obstruction or a change in the view. The intervals between "
                "pictures remain unobserved. Recorder index times are estimated from file write times. "
                "Source offsets are presentation offsets within the named original segments. "
                "Duplicate picture bytes do not add distinct observations.",
        "sampling": {"max_segments": MAX_WINDOWS, "window_seconds": WINDOW_SECONDS, "fps": FPS,
                     "decode_budget_seconds": DECODE_SECONDS},
        "appearance_thresholds": {"pixel_change": MAX_CHANGE, "colour_overlap": MIN_COLOUR},
        "distinct_pictures": 0,
        "windows": [],
    }
    endpoints, candidates = _review(buffer, folder, data, result, source_index)
    output.mkdir(mode=0o700)
    _contact(output, endpoints, candidates)
    (output / "review.json").write_text(json.dumps(result, indent=2) + "\n")
    return result
