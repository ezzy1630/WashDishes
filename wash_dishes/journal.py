"""Bounded detector history, separate from the household's transactional database.

Only detections are retained, never pictures or face features. A crash can lose the
pending five seconds; committed batches remain atomic. Empty frames matter too:
without them an absent dish and a stopped camera would look identical.
"""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from pathlib import Path

from .vision import OBSERVED_KINDS


class Journal:
    def __init__(self, path: Path, *, max_fps: float = 4, batch_seconds: float = 5,
                 batch_size: int = 32):
        if not math.isfinite(max_fps) or max_fps <= 0 or not 0 < batch_seconds <= 60 or batch_size < 1:
            raise ValueError("Journal needs a positive rate and bounded batches.")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, timeout=2, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA cache_size=-1024")
        self.conn.execute("CREATE TABLE IF NOT EXISTS frames(at REAL PRIMARY KEY, detections TEXT NOT NULL) WITHOUT ROWID")
        self.conn.execute("CREATE TABLE IF NOT EXISTS replayed_frames(at REAL PRIMARY KEY, detections TEXT NOT NULL) WITHOUT ROWID")
        self.conn.commit()
        self.max_fps, self.batch_seconds, self.batch_size = max_fps, batch_seconds, batch_size
        self.pending: list[tuple[float, str]] = []
        self.last_at: float | None = None
        self.last_flush = time.monotonic()
        self.closed = False

    def record(self, at: float, detections: Iterable[dict]) -> bool:
        """Queue one analyzed frame. No upsampling; duplicate/over-rate calls are skipped."""
        if not math.isfinite(at):
            raise ValueError("Frame time must be finite.")
        with self.lock:
            # Disk-full/locked failures must not turn an optional history into an
            # unbounded RAM queue. Preserve the failed batch and let the caller retry.
            if len(self.pending) >= self.batch_size:
                self.flush()
            # Frames at the camera's own rate arrive a little unevenly; only a faster source is thinned.
            if self.last_at is not None and abs(at - self.last_at) < .8 / self.max_fps:
                return False
            self.pending.append((at, _encode(detections, tracked=True)))
            self.last_at = at
            if len(self.pending) >= self.batch_size or time.monotonic() - self.last_flush >= self.batch_seconds:
                self.flush()
            return True

    def save_replay(self, frames: list[tuple[float, list[dict]]]) -> None:
        """Commit a verified recording window without rewriting live observations."""
        with self.lock, self.conn:
            self.conn.executemany("INSERT OR IGNORE INTO replayed_frames VALUES(?,?)",
                                  ((at, _encode(detections, tracked=False)) for at, detections in frames))

    def flush(self) -> None:
        with self.lock:
            if self.pending:
                with self.conn:
                    self.conn.executemany("INSERT OR REPLACE INTO frames VALUES(?,?)", self.pending)
                self.pending.clear()
            self.last_flush = time.monotonic()

    def prune(self, now: float, buffer_hours: float) -> int:
        """Call from the existing minute-scale cleanup loop; pages are reused."""
        if not math.isfinite(now) or not math.isfinite(buffer_hours) or buffer_hours <= 0:
            raise ValueError("Retention needs a finite time and positive buffer hours.")
        with self.lock:
            self.flush()
            with self.conn:
                cutoff = now - buffer_hours * 3600
                self.conn.execute("DELETE FROM replayed_frames WHERE at < ?", (cutoff,))
                return self.conn.execute("DELETE FROM frames WHERE at < ?", (cutoff,)).rowcount

    def frames(self, t0: float, t1: float, *, include_replay: bool = False,
               latest_gap: float | None = None) -> Iterator[dict]:
        """Stream an ordered snapshot without holding the writer's lock during a search."""
        self.flush()
        connection = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            connection.execute("PRAGMA cache_size=-1024")
            live = "SELECT at,detections FROM frames WHERE at BETWEEN :start AND :end"
            replay = """SELECT at,detections FROM replayed_frames r WHERE at BETWEEN :start AND :end
                        AND NOT EXISTS (SELECT 1 FROM frames f WHERE f.at=r.at)"""
            query = f"{live} UNION ALL {replay}" if include_replay else live
            params = {"start": t0, "end": t1}
            if latest_gap is not None:
                # The arrival state resets at a gap. Include the observation
                # before it so a still-present item reports the gap as unknown.
                boundary = connection.execute(f"""SELECT at FROM (
                    SELECT at, lag(at) OVER (ORDER BY at DESC) AS later FROM ({query})
                    ) WHERE later-at > :gap ORDER BY at DESC LIMIT 1""",
                    params | {"gap": latest_gap}).fetchone()
                if boundary is not None:
                    params["start"] = boundary[0]
            for at, detections in connection.execute(f"{query} ORDER BY at", params):
                yield {"at": at, "detections": json.loads(detections)}
        finally:
            connection.close()

    def bounds(self) -> tuple[float, float] | None:
        with self.lock:
            self.flush()
            first = self.conn.execute("SELECT at FROM frames ORDER BY at LIMIT 1").fetchone()
            last = self.conn.execute("SELECT at FROM frames ORDER BY at DESC LIMIT 1").fetchone()
            return (first[0], last[0]) if first else None

    def close(self) -> None:
        with self.lock:
            if not self.closed:
                self.flush()
                self.conn.close()
                self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _encode(detections: Iterable[dict], *, tracked: bool) -> str:
    kept = []
    for detection in detections:
        kind, score, box = detection.get("kind"), detection.get("score"), detection.get("box")
        if not isinstance(kind, str) or kind not in OBSERVED_KINDS or not isinstance(score, (int, float)) or not math.isfinite(score) or not .2 <= score <= 1:
            continue
        if not isinstance(box, (list, tuple)) or len(box) != 4 or not all(isinstance(v, (float, int)) and math.isfinite(v) for v in box):
            continue
        x, y, w, h = (round(float(v), 4) for v in box)
        if min(x, y) < 0 or min(w, h) <= 0 or x + w > 1.0001 or y + h > 1.0001:
            continue
        item = {"kind": kind, "score": round(score, 4), "box": [x, y, w, h]}
        if tracked and isinstance(detection.get("track_id"), int):
            item["track_id"] = detection["track_id"]
        kept.append(item)
    return json.dumps(kept, separators=(",", ":"))
