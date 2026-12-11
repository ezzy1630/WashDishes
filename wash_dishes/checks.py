from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .inventory import START_SCORE, area_for
from .store import Store
from .vision import box_iou

CHECK_TIMES = ("23:00", "07:00")
QUIET_SECONDS = 60
GIVE_UP = timedelta(hours=3)
CHECK_ROLES = ("dirty", "sink")
CHECK_SCORE = 0.2


def timezone() -> ZoneInfo:
    return ZoneInfo(os.getenv("WASHDISHES_TIMEZONE", "America/Los_Angeles"))


def label(slot: str) -> str:
    hour = int(slot[11:13])
    return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"


def due(store: Store, now: datetime) -> str | None:
    local = now.astimezone(timezone())
    for days in (0, 1):
        day = (local - timedelta(days=days)).date()
        for time in CHECK_TIMES:
            hour, minute = (int(part) for part in time.split(":"))
            start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone())
            slot = start.strftime("%Y-%m-%d %H:%M")
            if local < start or store.check(slot):
                continue
            if local - start >= GIVE_UP:
                store.save_check(slot, status="missed")
                continue
            return slot
    return None


def run(store: Store, media: Any, dataset: Any, slot: str, observed_at: datetime, image: Any, jpeg: bytes, areas: list[dict],
        detect: Callable[[dict], list[dict]], items: list[dict], verify: Callable[[Any, list[float]], dict | None] | None) -> dict:
    found: list[dict] = []
    for watched in (a for a in areas if a["role"] in CHECK_ROLES):
        for detection in detect(watched):
            area = area_for(detection["box"], areas)
            if (detection["score"] < CHECK_SCORE or not area or area["role"] not in CHECK_ROLES
                    or detection.get("detail_area", area["id"]) != area["id"]):
                continue
            same = next((f for f in found if box_iou(f["box"], detection["box"]) > 0.5), None)
            if same is None:
                found.append(detection)
            elif detection["score"] > same["score"]:
                found[found.index(same)] = detection
    dishes = []
    for detection in sorted(found, key=lambda d: (d["box"][1], d["box"][0])):
        area = area_for(detection["box"], areas)
        verdict = verify(image, detection["box"]) if verify else None
        if (verdict and not verdict["dish"]) or (not verdict and detection["score"] < START_SCORE):
            continue
        known = max(((box_iou(detection["box"], item["box"]), item) for item in items if not item.get("ignored")), key=lambda pair: pair[0], default=(0.0, None))
        obligation = known[1].get("obligation_id") if known[1] and known[0] >= 0.3 else None
        dishes.append({"box": [round(v, 5) for v in detection["box"]], "kind": detection["kind"], "area": area["name"],
                       "score": round(verdict["score"], 4) if verdict else None, "sample": verdict["sample"] if verdict else None, "obligation_id": obligation})
    photo = media.save_check_photo(jpeg)
    frame_id = None
    try:
        height, width = image.shape[:2]
        frame_id = dataset.save(jpeg, {"detections": [{"kind": d["kind"], "box": d["box"], "score": 1.0} for d in dishes], "size": [width, height]},
                                "Kitchen check", observed_at=observed_at)
    except OSError:
        pass
    record = store.save_check(slot, at=observed_at, photo=photo, dishes=dishes, frame_id=frame_id)
    for obligation_id in sorted({d["obligation_id"] for d in dishes if d["obligation_id"]}):
        item = store.obligation(obligation_id)
        if item["lifecycle"] == "open":
            store.event("kitchen_check", f"Still out at the {label(slot)} kitchen check", obligation_id, {"check_id": record["id"]})
            media.save_snapshot(obligation_id, jpeg, f"Still out at the {label(slot)} kitchen check", at=observed_at)
    return record


def answer(store: Store, dataset: Any, check_id: int, verdicts: list[bool], missed: int) -> dict:
    record = store.answer_check(check_id, verdicts, missed)
    if record["frame_id"] and missed == 0:
        try:
            dataset.update(record["frame_id"], [{"kind": d["kind"], "box": d["box"]} for d, keep in zip(record["dishes"], verdicts) if keep], "labeled")
        except (LookupError, ValueError, OSError):
            pass
    return record


def summary(store: Store) -> list[dict]:
    result = []
    for check in store.checks():
        kept = check["answer"]["verdicts"] if check["answer"] else [True] * len(check["dishes"])
        out = [d for d, keep in zip(check["dishes"], kept) if keep]
        result.append({"id": check["id"], "slot": check["slot"], "label": label(check["slot"]), "at": check["at"], "status": check["status"],
                       "photo_url": f"/api/checks/{check['id']}/photo" if check["photo"] else None, "dishes": check["dishes"],
                       "answer": check["answer"], "out": len(out) + (check["answer"]["missed"] if check["answer"] else 0),
                       "unlinked": sum(not d["obligation_id"] for d in out)})
    return result
