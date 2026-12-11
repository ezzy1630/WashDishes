import os
import time
from datetime import timedelta
from pathlib import Path

import pytest

from wash_dishes.recordings import finished, recordings, retained_segments
from wash_dishes.store import stamp, utcnow
from wash_dishes.tracing import TraceSearch


@pytest.fixture
def buffer(store):
    folder, oldest = store.root / "buffer", time.time() - 300
    for i in range(4):
        path = folder / f"1-{i:06d}.ts"
        path.write_bytes(b"x" * (i + 1))
        os.utime(path, (oldest + i * 10,) * 2)
    return folder


@pytest.fixture
def vanishing(buffer, monkeypatch):
    """Retention deletes the second file after it is listed and before it is read."""
    real, gone = Path.stat, buffer / "1-000001.ts"

    def stat(self, **kwargs):
        result = real(self, **kwargs)
        if self == gone:
            gone.unlink()  # so the next look at it fails
        return result

    monkeypatch.setattr(Path, "stat", stat)
    return buffer


def test_lists_oldest_first_and_leaves_out_the_open_file(buffer):
    assert [(r.path.name, r.size) for r in recordings(buffer)] == [(f"1-{i:06d}.ts", i + 1) for i in range(4)]
    assert [r.path.name for r in finished(buffer)] == ["1-000000.ts", "1-000001.ts", "1-000002.ts"]


def test_a_gap_is_left_open_instead_of_stretching_a_clip(buffer):
    os.utime(buffer / "1-000002.ts", (time.time() - 200,) * 2)
    assert all(end - start == pytest.approx(10) for start, end, _ in retained_segments(buffer))


def test_a_file_deleted_while_listing_does_not_stop_a_footage_search(vanishing, media, store):
    search = TraceSearch(store.root, store, media, None)
    job = {"id": "a" * 32, "from": stamp(utcnow() - timedelta(minutes=10)), "to": stamp(utcnow()), "status": "queued",
           "created_at": stamp(), "area": {"id": "x", "name": "x", "role": "dirty", "box": [0, 0, 1, 1]}, "candidates": [], "coverage": {}, "message": ""}
    search._path(job["id"]).mkdir(parents=True)
    search._write(job)
    search.run(job["id"])
    assert search.get(job["id"])["coverage"]["segments"] == 2
