"""Trace a checked set-down back to the surface the dish was picked up from."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from .evidence_claims import valid_camera_box
from .inventory import area_for
from .proof_checks import STOVE_WORDS, _coverage, _crop, _image, crop_change
from .proof_motion import preceding
from .recordings import retained_segments
from .tracing import recorded_photos, recording_gaps
from .vision import box_iou

REST_SECONDS = 1.5
ORIGIN_LOOKBACK = 15 * 60
UNRESOLVED_MOVE = "the footage does not link the moved dish to an earlier spot"
LATER_HANDLING = "later activity at the moved dish leaves its last use uncertain"


@dataclass(frozen=True)
class MoveOrigin:
    area: str
    box: list[float]
    at: float
    pickup_at: float
    jpeg: bytes
    arrived_at: float


def previous_surface(observations, box, areas, arrival_window, vacant):
    """Use only the continuous backwards track, ending at a sustained rest on another surface."""
    destination = area_for(box, areas)
    if destination is None:
        return None
    anchor_at, last_at, previous = None, None, box
    rest_at, rest_box, rest_area = None, None, None
    departed, cleared, joined_mask = None, False, False
    for at, current, jpeg, _ in observations:
        if not valid_camera_box(current) or not math.isfinite(at):
            break
        if last_at is None:
            if box_iou(current, box) < .5:
                break
            anchor_at = at
        elif not 0 < last_at - at <= 1 or math.dist(
                [current[0] + current[2] / 2, current[1] + current[3] / 2],
                [previous[0] + previous[2] / 2, previous[1] + previous[3] / 2]) > .09:
            break
        area_ratio = current[2] * current[3] / (box[2] * box[3])
        # A lid or hand can join the mask while the dish is still on the
        # destination. Require the mask to resolve at that same spot within one
        # second before looking for a carry.
        if area_ratio > 3.30 and departed is None and _coverage(box, current) >= .80:
            joined_mask = True
            continue
        # Perspective shrinks a dish farther from the camera, and a hand can
        # hide part of it during the carry. A stable source still needs a clear mask.
        if not .15 <= area_ratio <= 3.30:
            break
        last_at, previous = at, current
        area = area_for(current, areas)
        if box_iou(box, current) >= .35:
            if departed is not None:
                break
            joined_mask = False
            continue
        if joined_mask:
            break
        if departed is None:
            if not arrival_window[0] <= at <= arrival_window[1]:
                break
            departed = at
        if not cleared:
            if departed - at > 1:
                break
            cleared = vacant(jpeg)
        if area is None or area["id"] == destination["id"]:
            rest_at = None
            continue
        if rest_at is None or area["id"] != rest_area or box_iou(current, rest_box) < .60:
            rest_at, rest_box, rest_area = at, current, area["id"]
        if rest_at - at >= REST_SECONDS:
            if area["role"] != "dirty" or area_ratio < .20 or not cleared:
                return None
            return MoveOrigin(area["id"], current, at, rest_at, jpeg, anchor_at)
    return None


def find_origin(buffer, tracker, areas, data, before_jpeg, left_jpeg):
    """Track from the settled destination view and verify the origin actually emptied."""
    anchor = data["left_at"]

    def frames():
        yield anchor, left_jpeg, ""
        for at, jpeg, segment, _ in preceding(buffer, anchor):
            yield at, jpeg, segment

    box = data["box"]
    empty = _crop(_image(before_jpeg), box)
    occupied = _crop(_image(left_jpeg), box)

    def vacant(jpeg):
        view = _crop(_image(jpeg), box)
        unoccupied = crop_change(empty, view)
        return unoccupied < .25 and unoccupied + .08 < crop_change(occupied, view)

    appeared = data.get("arrival_anchor_at", data["putting_at"])
    window = max(data["before_at"] - 1, appeared - 6), appeared + 1
    origin = previous_surface(tracker.observe(frames(), box), box, areas, window, vacant)
    if origin is None:
        return None
    before = _crop(_image(origin.jpeg), origin.box)
    after = _crop(_image(left_jpeg), origin.box)
    return origin if crop_change(before, after) >= .20 else None


def prior_arrival(segments, journal, origin):
    """Bracket a previous set-down with the last steady different view and the current dish."""
    deadline = time.monotonic() + 45
    box = origin.box
    reference = _crop(_image(origin.jpeg), box)
    matched = origin.at
    different = []
    end = origin.at
    for _ in range(ORIGIN_LOOKBACK // 45):
        start = end - 45
        if recording_gaps(segments, start, end):
            return None
        people = [f for f in journal.frames(start - 1, end + 1) if any(
            d["kind"] == "person" and d["score"] >= .3 and _coverage(box, d["box"]) >= .30
            for d in f["detections"])]
        picks = recorded_photos(segments, [end - n for n in range(3, 46, 3)], deadline=deadline)
        if len(picks) != 15:
            return None
        for at, jpeg in sorted(picks.values(), reverse=True):
            if matched - at > 12:
                return None
            view = _crop(_image(jpeg), box)
            change = crop_change(reference, view)
            if change <= .14:
                matched = at
                different = []
            elif change >= .24 and not any(abs(f["at"] - at) <= 1 for f in people):
                if different and crop_change(different[0][2], view) >= .16:
                    different = []
                different.append((at, jpeg, view))
                if len(different) >= 3:
                    return _refine_arrival(segments, box, reference, different[0], matched, deadline)
            else:
                different = []
        end = start
    return None


def _refine_arrival(segments, box, reference, absent, present_at, deadline):
    before_at, before, empty = absent
    times = [before_at + n / 4 for n in range(1, int((present_at - before_at) * 4) + 1)]
    pictures = recorded_photos(segments, [*times, present_at], deadline=deadline)
    for at, jpeg in sorted(pictures.values()):
        view = _crop(_image(jpeg), box)
        if at > before_at and crop_change(reference, view) <= .14 and crop_change(empty, view) >= .24:
            return {"box": box, "before_at": before_at, "left_at": at, "putting_at": at}, before, jpeg
    return None


def find_chain(buffer, journal, tracker, areas, data, before, left):
    origin = find_origin(buffer, tracker, areas, data, before, left)
    if origin is None:
        return []
    area = next(a for a in areas if a["id"] == origin.area)
    if any(word in f"{area['id']} {area.get('name', '')}".lower() for word in STOVE_WORDS):
        return [origin]
    earlier = prior_arrival(retained_segments(buffer), journal, origin)
    previous = find_origin(buffer, tracker, areas, *earlier) if earlier else None
    return [origin, previous] if previous else [origin]
