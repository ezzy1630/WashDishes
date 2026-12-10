"""Re-detect bounded journal gaps from original recorder frames for proof searches."""
from __future__ import annotations

import re
import time

from .putdown import JOURNAL_SAMPLE_GAP, decoded_photos
from .recordings import retained_segments
from .tracing import recording_gaps

LOOKBACK = 15 * 60
# At one real frame per second allow for segment clock jitter. Longer holes
# are not evidence of continuity, even when file modification times are regular.
FRAME_GAP = 2


class ProofJournal:
    def __init__(self, journal):
        self.journal = journal

    def bounds(self):
        return self.journal.bounds()

    def frames(self, start, end, *, latest_gap=None):
        return self.journal.frames(start, end, include_replay=True, latest_gap=latest_gap)


def recover(journal, buffer, start, end, detect, *, deadline=None):
    """Replay holes between existing observations, newest first, within the search budget."""
    deadline = time.monotonic() + 180 if deadline is None else deadline
    timeline = [frame["at"] for frame in ProofJournal(journal).frames(start, end)]
    gaps = [(a, b) for a, b in zip(timeline, timeline[1:]) if b - a > JOURNAL_SAMPLE_GAP]
    if not gaps:
        return 0
    segments = retained_segments(buffer)
    restored = 0
    for lo, hi in reversed(gaps):
        if time.monotonic() >= deadline:
            break
        window = [s for s in segments if s[1] > lo and s[0] < hi]
        if recording_gaps(window, lo, hi, tolerance=.75):
            continue
        names = [re.fullmatch(r"(\d+)-(\d+)", segment[2].stem) for segment in window]
        if any(not a or not b or a[1] != b[1] or int(a[2]) + 1 != int(b[2]) for a, b in zip(names, names[1:])):
            continue
        replay = _observe(window, lo, hi, detect, deadline)
        if replay:
            journal.save_replay(replay)
            restored += 1
    return restored


def _observe(segments, lo, hi, detect, deadline):
    previous, frames = lo, []
    for segment in segments:
        if time.monotonic() >= deadline:
            return []
        pictures = decoded_photos(segment, t0=lo, t1=hi, fps=1, deadline=deadline)
        if not pictures:
            return []
        for at, picture in pictures:
            if not lo < at < hi:
                continue
            if not 0 < at - previous <= FRAME_GAP or time.monotonic() >= deadline:
                return []
            detections = detect(picture)
            if detections is None:  # Live analysis used the remaining inference budget.
                return []
            frames.append((at, detections))
            previous = at
    return frames if hi - previous <= FRAME_GAP and time.monotonic() < deadline else []
