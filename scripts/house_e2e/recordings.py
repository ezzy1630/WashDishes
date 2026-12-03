"""Read recorder segments using an explicit capture-time index."""
from __future__ import annotations

import csv
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from wash_dishes.video_frames import passthrough_option, source_frame_filter, timestamped_jpegs

PACIFIC = ZoneInfo("America/Los_Angeles")


def capture_time(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    return at if at.tzinfo else at.replace(tzinfo=PACIFIC)


@dataclass(frozen=True)
class Segment:
    path: Path
    start: datetime
    end: datetime


def indexed_segments(index: Path, footage: Path) -> list[Segment]:
    """Use the archive index, including actual gaps and camera timestamps."""
    with index.open(newline="") as source:
        rows = csv.DictReader(source, delimiter="\t")
        segments = []
        for row in rows:
            name = row["segment"]
            if not re.fullmatch(r"[\w-]+\.ts", name):
                raise ValueError(f"Invalid recording segment name {name!r}")
            start, end = capture_time(row["start_pt"]), capture_time(row["end_pt"])
            if end <= start:
                raise ValueError(f"Invalid capture interval for {name}")
            segments.append(Segment(footage / name, start, end))
    return sorted(segments, key=lambda entry: entry.start.timestamp())


def window_segments(segments: list[Segment], start: datetime, end: datetime) -> list[Segment]:
    return [entry for entry in segments if entry.end > start and entry.start < end]


def gaps(segments: list[Segment], start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    cursor = start
    missing = []
    for entry in window_segments(segments, start, end):
        if not entry.path.is_file():
            continue
        if entry.start > cursor:
            missing.append((cursor, entry.start))
        cursor = max(cursor, entry.end)
    if cursor < end:
        missing.append((cursor, end))
    return missing


def decoded_frames(entry: Segment, fps: float, *, width: int | None = None):
    """Sample source pictures at their recorded offsets, leaving stalls empty."""
    filters = source_frame_filter(fps)
    if width:
        filters += f",scale={width}:-2"
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-v", "info", "-xerror", "-threads", "2", "-i", str(entry.path),
         "-map", "0:v:0", "-an", "-vf", filters + ",showinfo", passthrough_option(), "passthrough", "-q:v", "3", "-f", "image2pipe",
         "-c:v", "mjpeg", "-threads", "2", "pipe:1"],
        check=True, capture_output=True, timeout=45,
    )
    for offset, picture in timestamped_jpegs(result):
        at = entry.start + timedelta(seconds=offset)
        if at < entry.end:
            yield at, picture
    if not result.stdout:
        raise ValueError(f"No video samples decoded from {entry.path.name}")
