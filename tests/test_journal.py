import json
import os
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from wash_dishes import putdown
from wash_dishes.journal import Journal
from wash_dishes.putdown import JOURNAL_ARRIVAL_GAP, JOURNAL_TOO_NEW, Arrival, journal_arrival

BOX = [.4, .6, .08, .07]
DISH = {"kind": "pan", "score": .8, "box": BOX}
PERSON = {"kind": "person", "score": .8, "box": [.35, .2, .2, .6], "track_id": 1}


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires ffmpeg")
def test_proof_and_archive_samplers_leave_stalled_video_empty(tmp_path, monkeypatch, stalled_video):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts/house_e2e"))
    from recordings import Segment, decoded_frames

    clip = stalled_video
    from wash_dishes import evaluation, story_use

    source = (0, 6, clip)
    assert [at for at, _ in putdown.decoded_photos(source, fps=4)] == [0, 4.1, 5.4]
    start = datetime(2026, 11, 30, tzinfo=timezone.utc)
    replay = Segment(clip, start, start + timedelta(seconds=6))
    assert [(at - start).total_seconds() for at, _ in decoded_frames(replay, 4)] == [0, 4.1, 5.4]
    length = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                            "-of", "csv=p=0", str(clip)]))
    finished = start.timestamp() + length
    os.utime(clip, (finished, finished))
    assert [(at - start).total_seconds() for at, _ in evaluation.frames(tmp_path, start, replay.end, 4)] == [0, 4.1, 5.4]
    motion = story_use.motion_samples([source], 0, 6, [0,0,1,1], deadline=time.monotonic()+10)
    assert [sample["at"] for sample in motion] == [4.1, 5.4]


def frame(at, dish=False, people=()):
    return {"at": at, "detections": ([DISH] if dish else []) + list(people)}


def test_roundtrip_filters_and_rounds_without_retaining_face_features(tmp_path):
    path = tmp_path / "journal.db"
    with Journal(path) as journal:
        raw = DISH | {"box": [.412345, .6, .08, .07], "embedding": [1, 2]}
        assert journal.record(1, [raw, PERSON, DISH | {"score": .19}, DISH | {"kind": "bottle"}, DISH | {"box": [0, 0, -1, 1]}])
        result = list(journal.frames(0, 2))
        assert result == [{"at": 1, "detections": [{"kind": "pan", "score": .8, "box": [.4123, .6, .08, .07]}, PERSON]}]
        assert raw["box"][0] == .412345
    with Journal(path) as reopened:
        assert list(reopened.frames(0, 2)) == result
        reopened.close()  # Shutdown and the context manager may both close it.


def test_throttle_batches_and_keeps_empty_frames(tmp_path):
    path = tmp_path / "journal.db"
    with Journal(path, max_fps=4, batch_size=3) as journal:
        assert journal.record(100, [])
        assert not journal.record(100.1, [DISH])
        assert journal.record(100.25, [DISH])
        with sqlite3.connect(path) as reader:
            assert reader.execute("SELECT count(*) FROM frames").fetchone()[0] == 0
        assert journal.record(100.5, [])
        with sqlite3.connect(path) as reader:
            assert reader.execute("SELECT count(*) FROM frames").fetchone()[0] == 3
        assert list(journal.frames(100, 100.25))[0]["detections"] == []


def test_timed_flush_prune_restart_and_backfill_out_of_order(tmp_path, monkeypatch):
    clock = [0]
    monkeypatch.setattr("wash_dishes.journal.time.monotonic", lambda: clock[0])
    path = tmp_path / "journal.db"
    with Journal(path) as journal:
        journal.record(7200, [DISH])
        clock[0] = 6
        journal.record(7201, [])
        assert not journal.pending
        journal.record(0, [])
        journal.record(3600, [])
        assert journal.prune(7200, 1) == 1
        assert journal.bounds() == (3600, 7201)
    with Journal(path) as journal:
        assert [f["at"] for f in journal.frames(0, 10000)] == [3600, 7200, 7201]


def test_crash_rollback_preserves_prior_batch(tmp_path):
    path = tmp_path / "journal.db"
    with Journal(path) as journal:
        journal.record(1, [])
        journal.flush()
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO frames VALUES(?,?)", (2, json.dumps([DISH])))
        conn.close()  # Simulate an uncommitted writer disappearing.
        assert [f["at"] for f in journal.frames(0, 3)] == [1]


def test_failed_writes_keep_a_bounded_retry_batch(tmp_path, monkeypatch):
    with Journal(tmp_path / "journal.db", batch_size=2) as journal:
        original = journal.flush
        def fail():
            raise sqlite3.OperationalError("disk full")
        monkeypatch.setattr(journal, "flush", fail)
        journal.record(1, [DISH])
        for at in range(2, 20):
            with pytest.raises(sqlite3.OperationalError):
                journal.record(at, [DISH])
            assert len(journal.pending) == 2
        monkeypatch.setattr(journal, "flush", original)
        journal.flush()
        assert [f["at"] for f in journal.frames(0, 20)] == [1, 2]


def test_read_snapshot_does_not_block_writer(tmp_path):
    with Journal(tmp_path / "journal.db") as journal:
        for at in range(10):
            journal.record(at, [])
        reading = journal.frames(0, 100)
        assert next(reading)["at"] == 0
        journal.record(11, [DISH])
        journal.flush()
        assert [f["at"] for f in reading] == list(range(1, 10))
        assert len(list(journal.frames(0, 100))) == 11


def test_arrival_tolerates_flicker_and_does_not_move_to_cooking():
    sequence = [frame(t, t >= 20 and t not in range(40, 46), [PERSON] if 70 <= t < 130 else []) for t in range(150)]
    arrival = journal_arrival(sequence, BOX, 149, family="vessel")
    assert isinstance(arrival, Arrival)
    assert arrival.before == 19 and arrival.appeared == 20 and arrival.clear == 20
    assert not arrival.left_behind


def test_final_continuous_presence_after_actual_removal():
    sequence = [frame(t, 10 <= t < 30 or t >= 60) for t in range(90)]
    arrival = journal_arrival(sequence, BOX, 89)
    assert isinstance(arrival, Arrival)
    assert arrival.before == 59 and arrival.appeared == 60


def test_class_flip_while_cooking_is_not_an_empty_spot():
    sequence = [frame(t, t >= 20) for t in range(150)]
    for item in sequence[40:90]:
        item["detections"] = [DISH | {"kind": "bowl"}]
    arrival = journal_arrival(sequence, BOX, 149, family="vessel")
    assert isinstance(arrival, Arrival) and arrival.appeared == 20


def test_patch_witness_bridges_detector_dropout_but_not_actual_removal():
    sequence = [frame(t, 20 <= t < 40 or t >= 90) for t in range(110)]
    unchanged = journal_arrival(sequence, BOX, 109, absence_is_clear=lambda _: False)
    removed = journal_arrival(sequence, BOX, 109, absence_is_clear=lambda _: True)
    assert unchanged.appeared == 20
    assert removed.appeared == 90
    assert "cannot resolve" in journal_arrival(sequence, BOX, 109, absence_is_clear=lambda _: None)


def test_person_occlusion_preserves_existing_dish():
    sequence = [frame(t, 10 <= t < 30 or t >= 400, [PERSON] if 30 <= t < 400 else []) for t in range(420)]
    arrival = journal_arrival(sequence, BOX, 419)
    assert isinstance(arrival, Arrival)
    assert arrival.appeared == 10
    assert not arrival.left_behind  # Cooking/obscuring an already-present pan is not a new arrival.


def test_long_initial_occlusion_is_departure_not_invented_putdown():
    sequence = [frame(t, t >= 400, [PERSON] if 20 <= t < 400 else []) for t in range(420)]
    arrival = journal_arrival(sequence, BOX, 419)
    assert isinstance(arrival, Arrival)
    assert arrival.before == 19 and arrival.appeared == 400
    assert arrival.left_behind and arrival.hidden_seconds == 383
    assert arrival.clear == 403  # Three seconds without the person confirms departure.


def test_person_changes_during_long_occlusion_are_not_attributed():
    sequence = [frame(t, t >= 400, [PERSON | {"track_id": 1 if t < 200 else 2}] if 20 <= t < 400 else []) for t in range(420)]
    assert "different or untracked" in journal_arrival(sequence, BOX, 419)


def test_missed_seated_person_frame_does_not_invent_empty_before():
    sequence = [frame(t, t >= 400, [PERSON] if t < 400 and t != 350 else []) for t in range(420)]
    assert journal_arrival(sequence, BOX, 419) == JOURNAL_TOO_NEW


def test_partial_dish_detection_during_long_occlusion_still_checks_person_continuity():
    sequence = [frame(t, t >= 30, [PERSON | {"track_id": 1 if t < 200 else 2}] if 20 <= t < 400 else []) for t in range(420)]
    assert "different or untracked" in journal_arrival(sequence, BOX, 419)


def test_missing_recording_never_counts_as_an_empty_spot():
    sequence = [frame(t) for t in range(20)] + [frame(t, True) for t in range(400, 420)]
    assert "gap" in journal_arrival(sequence, BOX, 419)


def test_already_present_and_single_detection_are_not_arrivals():
    assert journal_arrival([frame(t, True) for t in range(20)], BOX, 19) == JOURNAL_TOO_NEW
    assert isinstance(journal_arrival([frame(t, t == 19) for t in range(20)], BOX, 19), str)


def test_matching_coarse_family_and_nearby_object_size():
    assert putdown._matches(DISH | {"kind": "pot"}, BOX, "vessel")
    assert not putdown._matches(DISH | {"kind": "cup"}, BOX, "vessel")
    assert not putdown._matches(DISH | {"box": [.2, .3, .6, .6]}, BOX, None)
    assert not putdown._matches(DISH | {"box": [.5, .6, .08, .07]}, BOX, None)


def test_body_cover_penalizes_head_and_torso_not_extended_reach():
    assert putdown._body_cover(BOX, PERSON["box"]) > .3
    assert putdown._body_cover(BOX, [.2, .2, .22, .5]) < .3
    assert putdown._reach(BOX, [.2, .2, .22, .5]) < .1


def test_contact_witness_keeps_immediate_release_but_not_neighboring_activity():
    contact = {"at": 10, "person_box": [.2, .2, .25, .5]}
    release = {"at": 10.4, "person_box": [.2, .2, .19, .5]}
    late = release | {"at": 12}
    other = {"at": 10.4, "person_box": [.7, .2, .2, .5]}
    assert putdown._contact_candidates([release, late], BOX) == []
    assert putdown._contact_candidates([contact, release, late, other], BOX) == [contact, release]


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_nonfinite_time_is_rejected(tmp_path, value):
    with Journal(tmp_path / "journal.db") as journal:
        with pytest.raises(ValueError):
            journal.record(value, [])


def test_full_rate_decoder_keeps_frames_between_keyframes_and_real_times(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg unavailable")
    video = tmp_path / "sample.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=15",
                    "-t", "3", "-c:v", "libx264", "-threads", "1", "-g", "30", "-f", "mpegts", str(video)], check=True)
    result = putdown.decoded_photos((100, 103, video), t0=100.5, t1=101.1)
    assert len(result) == 9
    assert result[0][0] == pytest.approx(100 + 8 / 15, abs=.001)
    assert result[-1][0] == pytest.approx(100 + 16 / 15, abs=.001)
    assert all(jpeg.startswith(b"\xff\xd8") for _, jpeg in result)


def scene(dish):
    import io

    from PIL import Image, ImageDraw
    image = Image.new("RGB", (400, 300), "gray")
    draw = ImageDraw.Draw(image)
    draw.line((160, 180, 192, 201), fill="white", width=2)
    if dish:
        draw.ellipse((162, 181, 190, 199), fill="black", outline="white", width=3)
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


@pytest.mark.parametrize("covered,changed", [(True, True), (True, False), (False, True)])
def test_alternate_finds_the_appearance_change_during_a_journal_gap(tmp_path, monkeypatch, covered, changed):
    import time

    from wash_dishes import tracing

    empty, dish = scene(False), scene(True)
    clip = tmp_path / "clip.ts"
    recordings = [(0, 45, clip)] if covered else [(0, 19, clip), (22, 45, clip)]
    path = tmp_path / "journal.db"
    with Journal(path) as journal:
        for at in [0, 1, 10, 36, 37, 38]:
            journal.record(at, frame(at, at >= 36)["detections"])

    def picture(at):
        return at, empty if changed and at < 20 else dish

    monkeypatch.setattr(tracing, "recorded_photos", lambda _, times, **kw: {
        at: picture(at) for at in times
    })

    def decode(segment, *, fps, t0, t1, deadline):
        assert covered
        return [picture(at / fps) for at in range(int(t0 * fps), int(t1 * fps))]

    monkeypatch.setattr(putdown, "decoded_photos", decode)
    with tracing.recorded_detections(path) as connection:
        found = list(tracing.alternate_arrival(connection, recordings, BOX, 0, 45,
                                              deadline=time.monotonic() + 3, require_journal_gap=True))

    if not (covered and changed):
        assert found == []
        return
    assert found
    for proposal in found:
        assert proposal["before"]["jpeg"] == empty and proposal["left"]["jpeg"] == dish
        assert all(18 <= candidate["at"] <= 20.5 for candidate in proposal["candidates"])
        assert all(proposal["before"]["at"] < candidate["at"] < proposal["left"]["at"]
                   for candidate in proposal["candidates"])


@pytest.fixture(autouse=True)
def patches_from_pictures(monkeypatch):
    """Tests draw whole pictures; the finder's fast look at just the spot comes from the same ones."""
    monkeypatch.setattr(putdown, "decoded_patches", lambda segment, box, **window: [
        (at, putdown._jpeg_patch(jpeg, box)) for at, jpeg in putdown.decoded_photos(segment, **window)])


@pytest.mark.parametrize("detection_delay", [0, 4])
def test_finder_returns_ordered_real_frames_candidates_and_departure_metadata(tmp_path, monkeypatch, detection_delay):
    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    sequence = [frame(t, t >= 20 + detection_delay, [person] if 18 <= t <= 20 else []) for t in range(50)]
    with Journal(tmp_path / "journal.db") as journal:
        for f in sequence:
            journal.record(f["at"], f["detections"])
        monkeypatch.setattr(putdown, "segments", lambda _: [(0, 50, tmp_path / "clip.ts")])
        monkeypatch.setattr(putdown, "samples", lambda *args: [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 20 else empty, BOX)) for t in range(50)])
        monkeypatch.setattr(putdown, "decoded_photos", lambda _, **kw: [(t / 4, dish if t / 4 >= 20 else empty)
                                                                     for t in range(200) if kw["t0"] <= t / 4 <= kw["t1"]])
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 30, 49)
        assert isinstance(result, dict)
        assert result["method"] == "journal" and result["candidates"]
        assert result["before"]["at"] < result["putting"]["at"] < result["left"]["at"]
        assert result["before"]["jpeg"] == empty and result["left"]["jpeg"] == dish
        assert result["before"]["at"] < 20  # Never relabel a detector's late negative as empty.
        assert result["putting"]["person_box"] == person["box"]
        assert all(result["left"]["at"] - 5 < c["at"] < result["left"]["at"] for c in result["candidates"])
        assert result["putting_action"] == "putting it down"
        checked_people = []
        def nobody(jpeg):
            checked_people.append(jpeg)
            return []
        rejected = putdown.find_putdown_journal(journal, tmp_path, BOX, 30, 49, people=nobody)
        assert isinstance(rejected, str)  # An empty exact-person result can never produce a proof.
        assert len(checked_people) <= 14  # Two clear views, then a bounded candidate budget.


def test_finder_recovers_a_putdown_that_happened_during_a_journal_gap(tmp_path, monkeypatch):
    from wash_dishes import journal_replay

    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    buffer = tmp_path / "buffer"
    buffer.mkdir()
    for i in range(6):
        clip = buffer / f"123-{i:06}.ts"
        clip.touch()
        os.utime(clip, ((i + 1) * 10,) * 2)

    def observe(at):
        people = [person] if 18 <= at <= 20 else []
        return frame(at, at >= 20, people)

    def photo(at):
        return dish if at >= 20 else empty

    def decode(segment, *, t0, t1, fps=None, **_kwargs):
        return [(t / 4, photo(t / 4)) for t in range(200) if max(segment[0], t0) <= t / 4 < min(segment[1], t1)
                and (fps is None or t % 4 == 0)]

    monkeypatch.setattr(journal_replay, "decoded_photos", decode)
    monkeypatch.setattr(putdown, "decoded_photos", decode)
    monkeypatch.setattr(putdown, "samples", lambda seg, *_: [
        putdown.Sample(t, putdown._jpeg_patch(photo(t), BOX)) for t in range(int(seg[0]), int(seg[1]))])
    with Journal(tmp_path / "journal.db") as journal:
        for at in (*range(15), *range(26, 50)):
            journal.record(at, observe(at)["detections"])
        assert putdown.find_putdown_journal(journal, buffer, BOX, 30, 49) == JOURNAL_ARRIVAL_GAP

        # Feed the gap samples' real timestamps through the detector boundary.
        def replay(start, end, deadline):
            times = iter(range(15, 26))
            return journal_replay.recover(journal, buffer, 0, end,
                                          lambda _: observe(next(times))["detections"], deadline=deadline)

        found = putdown.find_putdown_journal(journal_replay.ProofJournal(journal), buffer, BOX, 30, 49, recover=replay)
        assert found["before"]["jpeg"] == empty
        assert found["left"]["jpeg"] == dish
        assert found["before"]["at"] < found["putting"]["at"] < found["left"]["at"]


def test_gap_search_skips_past_episodes_but_preserves_the_outage_boundary(tmp_path):
    with Journal(tmp_path / "journal.db") as journal:
        for at in (*range(10), *range(45, 60), *range(90, 100)):
            journal.record(at, [DISH])
        recent = list(journal.frames(0, 99, latest_gap=putdown.JOURNAL_SAMPLE_GAP))
        assert [f["at"] for f in recent] == [59, *range(90, 100)]
        assert journal_arrival(recent, BOX, 99) == JOURNAL_ARRIVAL_GAP


def log(seen, *, hide=lambda t: False, seconds=3600, every=1):
    """A detector log of one spot: seen(t) is how often the dish is reported at that moment."""
    import random
    chance = random.Random(4)
    for t in range(0, seconds, every):
        if not hide(t):
            yield frame(t, chance.random() < seen(t))


def test_the_log_finds_the_switch_through_misses_false_sightings_and_outages():
    # The detector reports the dish in under a third of the frames, and something else there 3% of the time.
    frames = list(log(lambda t: .3 if t >= 2000 else .03, hide=lambda t: 600 <= t < 900 or 2400 <= t < 2700))
    [switch] = putdown.detector_switches(frames, BOX)
    assert switch.empty <= 2000 <= switch.dish and switch.dish - switch.empty <= 90


def test_the_log_lists_each_stay_newest_first_and_a_person_in_the_way_is_no_evidence():
    blocking = PERSON | {"box": BOX}
    frames = [f if not 1500 <= f["at"] < 1700 else frame(f["at"], False, [blocking])
              for f in log(lambda t: .9 if 600 <= t < 1200 or t >= 1400 else 0)]
    newest, older = putdown.detector_switches(frames, BOX)
    assert newest.empty <= 1400 <= newest.dish
    assert older.empty <= 600 <= older.dish


def test_four_looks_a_second_weigh_the_same_as_one():
    once = list(log(lambda t: 1 if 2000 <= t else 0))
    fourfold = [f | {"at": f["at"] + i / 4} for f in once for i in range(4)]
    assert putdown.detector_switches(once, BOX) == putdown.detector_switches(fourfold, BOX)


def test_a_log_that_never_changed_or_never_saw_the_dish_has_no_switch():
    assert putdown.detector_switches(log(lambda t: 1), BOX) == []
    assert putdown.detector_switches(log(lambda t: 0), BOX) == []
    assert putdown.detector_switches([], BOX) == []


def test_finder_uses_the_log_where_a_frame_by_frame_walk_stops_at_an_outage(tmp_path, monkeypatch):
    """The detector stopped for ten seconds an hour after the dish landed: the dish still landed at 2000."""
    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    checked = []
    with Journal(tmp_path / "journal.db") as journal:
        for t in range(6000):
            if not 5500 <= t < 5510:
                journal.record(t, frame(t, t >= 2000, [person] if 1998 <= t <= 2000 else [])["detections"])
        monkeypatch.setattr(putdown, "segments", lambda _: [(t, t + 10, tmp_path / f"1-{t // 10:06}.ts") for t in range(0, 6000, 10)])

        def samples(segment, *_):
            checked.append(segment)
            return [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 2000 else empty, BOX)) for t in range(segment[0], segment[1], 2)]

        monkeypatch.setattr(putdown, "samples", samples)
        monkeypatch.setattr(putdown, "decoded_photos", lambda segment, **kw: [
            (t / 4, dish if t / 4 >= 2000 else empty) for t in range(segment[0] * 4, segment[1] * 4) if kw["t0"] <= t / 4 <= kw["t1"]])
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 5700, 5990)
    assert isinstance(result, dict), result
    assert abs(result["putting"]["at"] - 2000) <= 3 and result["before"]["at"] < 2000
    assert len(checked) < 40  # A walk back through the pictures needed over a hundred looks.


@pytest.mark.parametrize("next_prefix,next_number,previous_end,expected", [
    ("1", 1, 196.005, True),
    ("1", 1, 195.7, True),
    ("1", 1, 195.3, False),
    ("1", 2, 195.7, False),
    ("2", 0, 195.7, False),
])
def test_patch_rewinds_minutes_late_recognition_to_the_actual_reach(
        tmp_path, monkeypatch, next_prefix, next_number, previous_end, expected):
    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    with Journal(tmp_path / "journal.db") as journal:
        for t in range(300):
            journal.record(t, frame(t, t >= 200, [person] if 18 <= t <= 20 else [])["detections"])
        monkeypatch.setattr(putdown, "detector_switches", lambda *_, **__: [])  # The log alone found nothing.
        # The last keyframe in the containing clip is too far away, even
        # though the next clip starts five milliseconds after the lookup.
        seam = 196.005
        first = (0, previous_end, tmp_path / "1-000000.ts")
        second = (seam, 300, tmp_path / f"{next_prefix}-{next_number:06d}.ts")
        monkeypatch.setattr(putdown, "segments", lambda _: [first, second])
        def samples(segment, *_):
            times = range(194) if segment == first else (seam, *range(197, 300))
            return [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 20 else empty, BOX)) for t in times]
        monkeypatch.setattr(putdown, "samples", samples)
        monkeypatch.setattr(putdown, "decoded_photos", lambda _, **kw: [(t / 4, dish if t / 4 >= 20 else empty)
                                                                     for t in range(1200) if kw["t0"] <= t / 4 <= kw["t1"]])
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 230, 299)
        if not expected:
            assert result == "the recording has a gap while tracing the dish backwards"
            return
        assert isinstance(result, dict), result
        assert result["before"]["at"] < 20
        assert abs(result["putting"]["at"] - 20) <= 3
        assert result["rewind_patch_checks"] > 0


def test_finder_does_not_call_detector_for_missing_history(tmp_path):
    with Journal(tmp_path / "journal.db") as journal:
        assert putdown.find_putdown_journal(journal, tmp_path, BOX, 30, 50) == JOURNAL_TOO_NEW


@pytest.mark.parametrize("stays_until", [45, 85])
def test_brief_clear_glimpse_during_handling_cannot_be_the_left_frame(tmp_path, monkeypatch, stays_until):
    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    with Journal(tmp_path / "journal.db") as journal:
        for t in range(120):
            nearby = [person] if 18 <= t <= 19 or 23 <= t <= stays_until else []
            journal.record(t, frame(t, t >= 20, nearby)["detections"])
        monkeypatch.setattr(putdown, "journal_arrival", lambda *args, **kwargs: putdown.Arrival(17, 20, 21, False, "vessel"))
        monkeypatch.setattr(putdown, "segments", lambda _: [(0, 120, tmp_path / "clip.ts")])
        monkeypatch.setattr(putdown, "samples", lambda *args: [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 20 else empty, BOX)) for t in range(120)])
        monkeypatch.setattr(putdown, "decoded_photos", lambda _, **kw: [(t / 4, dish if t / 4 >= 20 else empty)
                                                                     for t in range(480) if kw["t0"] <= t / 4 <= kw["t1"]])
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 50, 119)
        if stays_until == 85:
            assert result == "the footage has no clear view after the handling finished"
        else:
            assert isinstance(result, dict), result
            assert result["left"]["at"] > 46 and result["putting"]["at"] < 22


@pytest.mark.parametrize("recording_gap", [False, True])
def test_settled_view_can_finish_just_past_the_placement_window(tmp_path, monkeypatch, recording_gap):
    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    with Journal(tmp_path / "journal.db") as journal:
        for at in range(50):
            people = [person] if 18 <= at <= 20 else [PERSON] if 23 <= at <= 28 else []
            journal.record(at, frame(at, at >= 20, people)["detections"])
        monkeypatch.setattr(putdown, "journal_arrival", lambda *args, **kwargs: Arrival(17, 20, 21, False, "vessel"))
        monkeypatch.setattr(putdown, "segments", lambda _: [(0, 50, tmp_path / "clip.ts")])
        monkeypatch.setattr(putdown, "samples", lambda *_: [
            putdown.Sample(t, putdown._jpeg_patch(dish if t >= 20 else empty, BOX)) for t in range(50)])
        monkeypatch.setattr(putdown, "decoded_photos", lambda _, *, t0, t1, **kw: [
            (t / 4, dish if t / 4 >= 20 else empty) for t in range(200) if t0 <= t / 4 < t1
            and not (recording_gap and 31 <= t / 4 < 32)])

        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 40, 49)
        if recording_gap:
            assert result == "the footage has no clear view after the handling finished"
        else:
            assert isinstance(result, dict), result
            assert 18 <= result["putting"]["at"] <= 20.75
            assert result["left"]["at"] > 31
            assert result["left"]["at"] - result["settled_at"] >= 3


def test_departure_occlusion_does_not_discard_the_actual_release(tmp_path, monkeypatch):
    # The pan is released at 20, but the person still obscures its spot until 28.
    # Choosing candidates only in the five seconds before the clear Left photo
    # loses the release and sends the finder backwards to an unrelated episode.
    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    with Journal(tmp_path / "journal.db") as journal:
        for t in range(60):
            nearby = [person] if 18 <= t <= 20 else [PERSON] if 21 <= t <= 28 else []
            journal.record(t, frame(t, t >= 20, nearby)["detections"])
        monkeypatch.setattr(putdown, "segments", lambda _: [(0, 60, tmp_path / "clip.ts")])
        monkeypatch.setattr(putdown, "samples", lambda *args: [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 20 else empty, BOX)) for t in range(60)])
        monkeypatch.setattr(putdown, "decoded_photos", lambda _, **kw: [(t / 4, dish if t / 4 >= 20 else empty)
                                                                     for t in range(240) if kw["t0"] <= t / 4 <= kw["t1"]])
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 40, 59)
        assert isinstance(result, dict), result
        assert result["before"]["at"] < 20
        assert 18 <= result["putting"]["at"] <= 20.75
        assert result["left"]["at"] > 28
        assert result["putting"]["person_box"] == person["box"]


def test_late_journal_contact_without_exact_contact_cannot_hide_the_release(tmp_path, monkeypatch):
    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)

    def photo(at):
        jpeg = dish if at >= 20 else empty
        return jpeg + b"visible release" if 18 <= at <= 20.5 else jpeg

    with Journal(tmp_path / "journal.db") as journal:
        for at in range(60):
            nearby = [person] if 18 <= at <= 20 or at == 29 else [PERSON] if 21 <= at <= 28 else []
            journal.record(at, frame(at, at >= 20, nearby)["detections"])
        monkeypatch.setattr(putdown, "journal_arrival", lambda *args, **kwargs: Arrival(17, 20, 29, False, "vessel"))
        monkeypatch.setattr(putdown, "segments", lambda _: [(0, 60, tmp_path / "clip.ts")])
        monkeypatch.setattr(putdown, "samples", lambda *_: [
            putdown.Sample(t, putdown._jpeg_patch(photo(t), BOX)) for t in range(60)])
        monkeypatch.setattr(putdown, "decoded_photos", lambda _, *, t0, t1, **kw: [
            (t / 4, photo(t / 4)) for t in range(240) if t0 <= t / 4 < t1])

        result = putdown.find_putdown_journal(
            journal, tmp_path, BOX, 40, 59,
            people=lambda jpeg: [person] if jpeg.endswith(b"visible release") else [],
        )
        assert isinstance(result, dict), result
        assert 18 <= result["putting"]["at"] <= 20.5
        assert result["left"]["at"] > 29


@pytest.mark.parametrize("others", [0, 1])
def test_neighboring_person_without_box_contact_must_be_the_only_one_in_the_kitchen(tmp_path, monkeypatch, others):
    person = PERSON | {"box": [.2, .2, .19, .5]}
    assert putdown._reach(BOX, person["box"]) < .1
    across_the_room = [PERSON | {"box": [.8, .2, .15, .5]}] * others
    empty, dish = scene(False), scene(True)
    with Journal(tmp_path / "journal.db") as journal:
        for t in range(50):
            journal.record(t, frame(t, t >= 20, across_the_room + [person] if 18 <= t <= 20 else [])["detections"])
        monkeypatch.setattr(putdown, "segments", lambda _: [(0, 50, tmp_path / "clip.ts")])
        monkeypatch.setattr(putdown, "samples", lambda *args: [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 20 else empty, BOX)) for t in range(50)])
        monkeypatch.setattr(putdown, "decoded_photos", lambda _, **kw: [(t / 4, dish if t / 4 >= 20 else empty)
                                                                     for t in range(200) if kw["t0"] <= t / 4 <= kw["t1"]])
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 30, 49)
        assert isinstance(result, str if others else dict), result


def test_earlier_clear_view_prevents_uncovering_an_old_dish_becoming_arrival(tmp_path, monkeypatch):
    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    def picture(t):
        return dish if t >= 20 and not 100 <= t < 140 else empty
    with Journal(tmp_path / "journal.db") as journal:
        for t in range(-100, 300):
            nearby = [person] if 18 <= t <= 20 or 130 <= t <= 140 else []
            journal.record(t, frame(t, t >= 200, nearby)["detections"])
        monkeypatch.setattr(putdown, "segments", lambda _: [(-100, 300, tmp_path / "clip.ts")])
        monkeypatch.setattr(putdown, "samples", lambda *args: [putdown.Sample(t, putdown._jpeg_patch(picture(t), BOX)) for t in range(-100, 300)])
        monkeypatch.setattr(putdown, "decoded_photos", lambda _, **kw: [(t / 4, picture(t / 4))
                                                                     for t in range(-400, 1200) if kw["t0"] <= t / 4 <= kw["t1"]])
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 230, 299)
        assert isinstance(result, dict), result
        assert abs(result["putting"]["at"] - 20) <= 3
        assert result["before"]["at"] < 20


def test_finder_rejects_missing_video_even_when_journal_has_an_arrival(tmp_path, monkeypatch):
    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    with Journal(tmp_path / "journal.db") as journal:
        for t in range(50):
            journal.record(t, frame(t, t >= 20, [person] if 18 <= t <= 20 else [])["detections"])
        monkeypatch.setattr(putdown, "segments", lambda _: [(0, 18, tmp_path / "before.ts"), (24, 50, tmp_path / "after.ts")])
        monkeypatch.setattr(putdown, "samples", lambda seg, *args: [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 20 else empty, BOX))
                                                                  for t in range(int(seg[0]), int(seg[1]))])
        monkeypatch.setattr(putdown, "decoded_photos", lambda *a, **k: pytest.fail("A known recording gap must stop refinement"))
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 30, 49)
        assert isinstance(result, str) and "recording has a gap" in result


def test_long_occlusion_finder_selects_departure_and_preserves_caption(tmp_path, monkeypatch):
    person = PERSON | {"box": [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    with Journal(tmp_path / "journal.db") as journal:
        for t in range(450):
            journal.record(t, frame(t, t >= 400, [person] if 20 <= t < 400 else [])["detections"])
        monkeypatch.setattr(putdown, "segments", lambda _: [(0, 450, tmp_path / "clip.ts")])
        monkeypatch.setattr(putdown, "samples", lambda *args: [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 400 else empty, BOX)) for t in range(450)])
        monkeypatch.setattr(putdown, "decoded_photos", lambda _, **kw: [(t / 4, dish if t / 4 >= 400 else empty)
                                                                     for t in range(1800) if kw["t0"] <= t / 4 <= kw["t1"]])
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 430, 449)
        assert isinstance(result, dict)
        assert result["putting_action"] == "left it behind"
        assert result["before"]["at"] < 20
        assert 398 <= result["putting"]["at"] < 400
        assert result["left"]["at"] >= 400


@pytest.mark.parametrize("earlier_kind", ["pan", "cup"])
def test_earlier_cutoff_searches_previous_episode_and_excludes_all_later_candidates(tmp_path, monkeypatch, earlier_kind):
    person = PERSON | {'box': [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    def present(t):
        return 20 <= t < 45 or t >= 90
    with Journal(tmp_path / 'journal.db') as journal:
        for t in range(140):
            detections = frame(t, present(t), [person] if 18 <= t <= 20 or 88 <= t <= 90 else [])['detections']
            if t < 90:
                detections = [d | {'kind': earlier_kind} if d['kind'] == 'pan' else d for d in detections]
            journal.record(t, detections)
        monkeypatch.setattr(putdown, 'segments', lambda _: [(0, 140, tmp_path / 'clip.ts')])
        monkeypatch.setattr(putdown, 'samples', lambda *args: [putdown.Sample(t, putdown._jpeg_patch(dish if present(t) else empty, BOX)) for t in range(140)])
        monkeypatch.setattr(putdown, 'decoded_photos', lambda _, **kw: [(t / 4, dish if present(t / 4) else empty)
                                                                     for t in range(560) if kw['t0'] <= t / 4 <= kw['t1']])
        latest = putdown.find_putdown_journal(journal, tmp_path, BOX, 120, 139)
        assert isinstance(latest, dict), latest
        assert abs(latest['putting']['at'] - 90) < 3
        cutoff = latest['before']['at']
        earlier = putdown.find_putdown_journal(journal, tmp_path, BOX, 120, 139, earlier_than=cutoff)
        if earlier_kind == 'cup':
            assert isinstance(earlier, str)  # A previous cup cannot be this pan's arrival.
            return
        assert isinstance(earlier, dict), earlier
        assert abs(earlier['putting']['at'] - 20) < 3
        assert all(c['at'] < cutoff for c in [earlier['putting'], *earlier['candidates']])
        assert isinstance(putdown.find_putdown_journal(journal, tmp_path, BOX, 120, 139,
                                                     earlier_than=earlier['before']['at']), str)


@pytest.mark.parametrize('finder', ['journal', 'patch'])
def test_expired_finder_budget_does_not_decode(tmp_path, monkeypatch, finder):
    monkeypatch.setattr(putdown.time, 'monotonic', lambda: 50)
    monkeypatch.setattr(putdown, 'segments', lambda *_: pytest.fail('Expired search must not decode'))
    with Journal(tmp_path / 'journal.db') as journal:
        if finder == 'journal':
            result = putdown.find_putdown_journal(journal, tmp_path, BOX, 100, 200, deadline=50)
        else:
            result = putdown.find_putdown(tmp_path, BOX, 100, 200, deadline=50)
        assert result == putdown.SEARCH_TIMEOUT


def test_patch_fallback_cannot_return_a_later_arrival_on_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(putdown, '_find_putdown', lambda *args, **kwargs: {'putting': {'at': 50}})
    assert isinstance(putdown.find_putdown(tmp_path, BOX, 100, 200, earlier_than=50), str)
    assert putdown.find_putdown(tmp_path, BOX, 100, 200, earlier_than=51)['putting']['at'] == 50


def test_finder_stops_between_decodes_when_shared_budget_expires(tmp_path, monkeypatch):
    clock, decoded = [0.0], []
    monkeypatch.setattr(putdown.time, 'monotonic', lambda: clock[0])
    with Journal(tmp_path / 'journal.db') as journal:
        for t in range(60):
            journal.record(t, frame(t, t >= 20)['detections'])
        monkeypatch.setattr(putdown, 'segments', lambda _: [(i, i + 3, tmp_path / f'{i}.ts') for i in range(0, 60, 3)])
        def samples(seg, box):
            decoded.append(seg[0])
            clock[0] += 6
            return [putdown.Sample(seg[0] + 1, putdown._jpeg_patch(scene(True), BOX))]
        monkeypatch.setattr(putdown, 'samples', samples)
        monkeypatch.setattr(putdown, 'decoded_photos', lambda *args, **kwargs: pytest.fail('Budget expired before refinement'))
        assert putdown.find_putdown_journal(journal, tmp_path, BOX, 30, 59, deadline=10) == putdown.SEARCH_TIMEOUT
        assert len(decoded) == 2 and clock[0] == 12  # At most the in-flight decode may overrun.


@pytest.mark.parametrize("detection_every", [1, 5])
def test_retry_reanchors_before_a_long_person_occlusion(tmp_path, monkeypatch, detection_every):
    person = PERSON | {'box': [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    with Journal(tmp_path / 'journal.db') as journal:
        for t in range(140):
            journal.record(t, frame(t, t >= 20 and t % detection_every == 0, [person] if 18 <= t <= 20 or 35 <= t < 80 else [])['detections'])
        monkeypatch.setattr(putdown, 'segments', lambda _: [(0, 140, tmp_path / 'clip.ts')])
        monkeypatch.setattr(putdown, 'samples', lambda *args: [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 20 else empty, BOX)) for t in range(140)])
        monkeypatch.setattr(putdown, 'decoded_photos', lambda _, **kw: [(t / 4, dish if t / 4 >= 20 else empty)
                                                                     for t in range(560) if kw['t0'] <= t / 4 <= kw['t1']])
        earlier = putdown.find_putdown_journal(journal, tmp_path, BOX, 120, 139, earlier_than=70)
        assert isinstance(earlier, dict), earlier
        assert abs(earlier['putting']['at'] - 20) < 3


def test_exact_person_check_can_resolve_a_coarse_miss_or_body_box(tmp_path, monkeypatch):
    person = PERSON | {'box': [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    with Journal(tmp_path / 'journal.db') as journal:
        for t in range(50):
            journal.record(t, frame(t, t >= 20, [PERSON] if 18 <= t <= 19 else [])['detections'])
        monkeypatch.setattr(putdown, 'segments', lambda _: [(0, 50, tmp_path / 'clip.ts')])
        monkeypatch.setattr(putdown, 'samples', lambda *args: [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 20 else empty, BOX)) for t in range(50)])
        monkeypatch.setattr(putdown, 'decoded_photos', lambda _, **kw: [(t / 4, dish if t / 4 >= 20 else empty)
                                                                     for t in range(200) if kw['t0'] <= t / 4 <= kw['t1']])
        assert isinstance(putdown.find_putdown_journal(journal, tmp_path, BOX, 30, 49, people=lambda _: [person]), str)
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, 30, 49, earlier_than=29, people=lambda _: [person])
        assert isinstance(result, dict), result
        assert abs(result['putting']['at'] - 20) < 3
        assert all(c['person_box'] == person['box'] for c in result['candidates'])
        # A journal hint never bypasses the exact-frame body/absence veto.
        for actual in ([], [PERSON]):
            assert isinstance(putdown.find_putdown_journal(journal, tmp_path, BOX, 30, 49, earlier_than=29,
                                                          people=lambda _: actual), str)


@pytest.mark.parametrize('clear_at', [60, 180])
def test_refined_putdown_obeys_the_arrival_gap_limit(tmp_path, monkeypatch, clear_at):
    person = PERSON | {'box': [.2, .2, .25, .5]}
    empty, dish = scene(False), scene(True)
    end = clear_at + 30
    with Journal(tmp_path / 'journal.db') as journal:
        for t in range(end):
            journal.record(t, frame(t, t >= 20, [person] if 18 <= t <= clear_at - 5 else [])['detections'])
        monkeypatch.setattr(putdown, 'journal_arrival', lambda *args, **kwargs: putdown.Arrival(17, 20, clear_at, False, 'vessel'))
        monkeypatch.setattr(putdown, 'segments', lambda _: [(0, end, tmp_path / 'clip.ts')])
        monkeypatch.setattr(putdown, 'samples', lambda *args: [putdown.Sample(t, putdown._jpeg_patch(dish if t >= 20 else empty, BOX)) for t in range(end)])
        monkeypatch.setattr(putdown, 'decoded_photos', lambda _, **kw: [(t / 4, dish if t / 4 >= 20 else empty)
                                                                     for t in range(end * 4) if kw['t0'] <= t / 4 <= kw['t1']])
        result = putdown.find_putdown_journal(journal, tmp_path, BOX, end - 15, end - 1)
        if clear_at > putdown.MAX_GAP:
            assert result == 'the put-down is hidden across too long a gap'
        else:
            assert isinstance(result, dict), result
            assert result['putting']['at'] < clear_at
