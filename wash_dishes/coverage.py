"""Coverage of recording and new dish observations, shared by both web listeners."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from .store import parse_stamp, stamp, utcnow


def _fresh(at, now) -> bool:
    try:
        return isinstance(at, str) and 0 <= (now - parse_stamp(at)).total_seconds() <= 30
    except (ValueError, OverflowError):
        return False


def coverage(store, *, diagnostics=False):
    settings = store.settings()
    try:
        heartbeat = json.loads((store.root / "learning-camera.json").read_text())
        if not isinstance(heartbeat, dict):
            heartbeat = {}
    except (ValueError, OSError):
        heartbeat = {}
    try:
        finished = (store.root / "last-closed-segment").stat().st_mtime
        recorded_at = stamp(datetime.fromtimestamp(finished, timezone.utc))
    except (OSError, OverflowError, ValueError):
        recorded_at = None

    now = utcnow()
    frame_at = heartbeat.get("frame_at")
    since = None
    if not settings["camera_enabled"] or not settings["vision_enabled"]:
        state, message = "paused", "Dish detection is switched off. New dishes may be missing."
    elif not _fresh(frame_at, now) or not _fresh(heartbeat.get("at"), now):
        state, message = "unknown", "Recent dish detection could not be confirmed."
    elif heartbeat.get("zones_settled") is False:
        state, message = "paused", "The camera view needs checking. New dishes are paused."
        since = heartbeat.get("zone_state_since")
    elif heartbeat.get("zones_settled") is not True:
        state, message = "unknown", "The monitored kitchen areas have not been verified."
    elif not _fresh(recorded_at, now):
        state, message = "unknown", "Dish detection is active. Recent recording could not be confirmed."
    else:
        state, message = "ready", "Recording and dish detection are active."

    result = {"state": state, "message": message, "since": since}
    if diagnostics:
        with store.lock:
            evidence = store.conn.execute(
                "SELECT created_at FROM evidence WHERE kind IN ('snapshot','filmstrip') "
                "ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        result.update(recorded_at=recorded_at, analyzed_at=frame_at,
                      zones_settled=heartbeat.get("zones_settled"),
                      last_evidence_at=evidence[0] if evidence else None)
    return result
