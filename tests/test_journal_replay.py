import os

import pytest

from wash_dishes.journal import Journal
from wash_dishes.putdown import JOURNAL_ARRIVAL_GAP, journal_arrival

BOX = [.4, .6, .08, .07]
DISH = {"kind": "pan", "score": .8, "box": BOX}


@pytest.mark.parametrize("hole", [None, "file", "frames", "detector_busy"])
def test_proof_arrival_replays_real_frames_and_leaves_missing_video_unknown(tmp_path, monkeypatch, hole):
    from wash_dishes import journal_replay

    buffer = tmp_path / "buffer"
    buffer.mkdir()
    for index, end in enumerate((100, 110, 120, 130, 140)):
        if hole == "file" and end == 120:
            continue
        path = buffer / f"123-{index:06}.ts"
        path.touch()
        os.utime(path, (end, end))

    def decode(segment, **_kwargs):
        start, end, _ = segment
        return [(at, b"pan" if at >= 115 else b"empty")
                for at in range(int(start), int(end)) if hole != "frames" or not 113 <= at < 119]

    monkeypatch.setattr(journal_replay, "decoded_photos", decode)
    with Journal(tmp_path / "journal.db") as journal:
        for at in [99, 100, 101, 102, 126, 127, 128, 129]:
            journal.record(at, [DISH] if at >= 126 else [])
        assert journal_arrival(journal.frames(99, 129), BOX, 129) == JOURNAL_ARRIVAL_GAP
        def detect(jpeg):
            if jpeg == b"pan":
                return None if hole == "detector_busy" else [DISH]
            return []

        journal_replay.recover(journal, buffer, 99, 129, detect)
        assert journal_arrival(journal.frames(99, 129), BOX, 129) == JOURNAL_ARRIVAL_GAP

    with Journal(tmp_path / "journal.db") as journal:
        arrival = journal_arrival(journal_replay.ProofJournal(journal).frames(99, 129), BOX, 129)
    if hole:
        assert arrival == JOURNAL_ARRIVAL_GAP
    else:
        assert (arrival.before, arrival.appeared) == (114, 115)
