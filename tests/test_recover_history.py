import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from scripts import recover_history as recovery

START = recovery.parse_at("2026-11-29T23:59:00-08:00")
BOX = [.3, .3, .1, .1]
AREA = {"box": [.1, .1, .6, .6], "id": "sink", "name": "Sink", "role": "sink"}
DISH = {"kind": "bowl", "score": .8, "box": BOX}
PERSON = {"kind": "person", "score": .8, "box": [.24, .2, .25, .4]}


def journal(tmp_path, *, absence=(), gap=()):
    path = tmp_path / "frames.jsonl"
    origin = int(START)
    frames = []
    for t in range(-120, 390, 5):
        if t in gap:
            continue
        detections = [PERSON] if t == 0 else []
        if t >= 10 and t not in absence:
            detections.append(DISH)
        frames.append(json.dumps([origin+t, detections]))
    path.write_text("\n".join(frames))
    return path


def history(items=()):
    return {"settings": {"deadline_minutes": 5, "areas": [AREA]},
            "items": list(items), "weeks": [{"start": "2026-11-23", "sha256": "example"}]}


def recordings(tmp_path, *, missing=()):
    manifest = tmp_path / "segments.tsv"
    files = tmp_path / "footage"
    files.mkdir()
    lines = []
    for n, at in enumerate(range(int(START)-120, int(START)+420, 10)):
        name = f"1000-{n:06}.ts"
        lines.append(f"{name}\t{(at+2)*1_000_000_000}\t3")
        if n not in missing:
            (files / name).write_bytes(b"vid")
    manifest.write_text("\n".join(lines))
    return recovery.Recordings(manifest, [files], 2)


def test_replay_converges_in_separate_database_and_uses_deadline_week(tmp_path):
    video = recordings(tmp_path)
    source = journal(tmp_path)
    before = source.read_bytes()
    first = recovery.replay_queue(source, history(), video, START, START + 380)
    second = recovery.replay_queue(source, history(), video, START, START + 380)
    assert first == second
    [case] = first["cases"]
    assert case["first_detection"].startswith("2026-11-29T23:59:10")
    assert case["week"]["start"] == "2026-11-30"
    assert case["week"]["closed"] is False
    assert first["closed_week_snapshot_hashes"] == [{"start": "2026-11-23", "sha256": "example"}]
    path = tmp_path / "queue.sqlite"
    for result in (first, second):
        recovery.write_queue(path, result)
    with sqlite3.connect(path) as connection:
        [(row,)] = connection.execute("SELECT data FROM recovery_cases")
    assert json.loads(row) == case
    assert source.read_bytes() == before


def test_missing_dish_and_missing_journal_do_not_bridge_deadline(tmp_path):
    missing = range(60, 270, 5)
    source = journal(tmp_path, absence=missing)
    assert recovery.replay(source, [AREA], START, START + 380, 300)[0] == []
    source = journal(tmp_path, gap=missing)
    cases, coverage = recovery.replay(source, [AREA], START, START + 380, 300)
    assert not cases
    assert coverage["max_interval_seconds"] == 215
    assert coverage["intervals_over_60_seconds"]


def test_preexisting_track_does_not_turn_into_new_deposit(tmp_path):
    source = journal(tmp_path)
    frames = [json.loads(line) for line in source.read_text().splitlines()]
    for at, detections in frames:
        if at <= START + 5:
            detections.append(DISH)
    source.write_text("\n".join(map(json.dumps, frames)))
    assert recovery.replay(source, [AREA], START, START + 380, 300)[0] == []


def test_overlapping_production_record_is_flagged_even_with_different_kind(tmp_path):
    item = {"id": 27, "created_at": recovery.stamp(START - 10), "resolved_at": None,
            "last_seen_at": recovery.stamp(START), "location": "Sink", "box": json.dumps(BOX),
            "lifecycle": "open", "dishes": '[{"kind":"plate"}]'}
    video = recordings(tmp_path)
    source = journal(tmp_path)
    [case] = recovery.replay_queue(source, history([item]), video, START, START + 380)["cases"]
    assert case["possible_production_duplicates"] == [27]
    old = item | {"resolved_at": recovery.stamp(START - 200), "lifecycle": "resolved"}
    assert recovery.possible_duplicates(case, [old]) == []


def visual_review(video):
    evidence = {}
    for panel, ts in zip(recovery.EVIDENCE_ORDER, (START - 10, START - 5, START + 5, START + 10, START + 315)):
        segment = video.at(ts, ts)[0]
        evidence[panel] = {"at": recovery.stamp(ts), "segment": segment.name, "offset": 2}
    return {"status": "recovered", "notes": "Visible food on the bowl.",
            "continuity": "The bowl remains in the same spot across reviewed footage.",
            "evidence": evidence}


def test_visual_review_requires_video_coverage_and_late_observation(tmp_path, monkeypatch):
    video = recordings(tmp_path)
    payload = recovery.replay_queue(journal(tmp_path), history(), video, START, START + 380)
    [case] = payload["cases"]
    review = visual_review(video)
    before = review["evidence"]["before"]
    review["evidence"]["still_here"] = before
    with pytest.raises(ValueError, match="in-window deadline"):
        recovery.apply_reviews(payload, {case["id"]: review}, video, tmp_path)
    video.file(video.at(START + 150, START + 150)[0]).unlink()
    with pytest.raises(ValueError, match="recording gap"):
        recovery.apply_reviews(payload, {case["id"]: visual_review(video)}, video, tmp_path)
    with pytest.raises(ValueError, match="unknown candidates"):
        recovery.apply_reviews(payload, {"replacement": {}}, video, tmp_path)

    def simulated_panel(out, case_id, panel, source, at, offset):
        assert isinstance(source, Path)
        return {"at": at, "segment": source.name, "offset": offset, "image": panel}

    video.folders[0].joinpath(video.at(START + 150, START + 150)[0].name).write_bytes(b"vid")
    monkeypatch.setattr(recovery, "extract_panel", simulated_panel)
    recovery.apply_reviews(payload, {case["id"]: visual_review(video)}, video, tmp_path)
    assert case["review_queue"] == "operator_review"
    assert case["verified_deadline"] == recovery.stamp(START + 310)
    assert "Still here" in recovery.render(payload)


def test_closed_week_archive_never_becomes_an_operator_review(tmp_path, monkeypatch):
    video = recordings(tmp_path)
    payload = recovery.replay_queue(journal(tmp_path), history(), video, START, START + 380)
    payload["closed_week_snapshot_hashes"].append({"start": "2026-11-30", "sha256": "frozen"})
    [case] = payload["cases"]
    monkeypatch.setattr(recovery, "extract_panel", lambda out, case_id, panel, source, at, offset: {"at": at})
    recovery.apply_reviews(payload, {case["id"]: visual_review(video)}, video, tmp_path)
    assert case["review_queue"] == "closed_week_archive"
    assert payload["closed_week_snapshot_hashes"][-1]["sha256"] == "frozen"


def test_stamp_needs_timezone():
    with pytest.raises(ValueError, match="UTC offset"):
        recovery.parse_at(datetime.now().isoformat())


def test_recovery_database_rejects_unrelated_store(tmp_path):
    path = tmp_path / "queue.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE obligations (id INTEGER)")
        connection.execute("INSERT INTO obligations VALUES (42)")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="unrelated tables"):
        recovery.write_queue(path, {"cases": []})
    assert path.read_bytes() == before
