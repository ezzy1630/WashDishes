import io
import json
import os
import shutil
import subprocess

import pytest
from PIL import Image, ImageDraw

from wash_dishes import proof_continuity, proof_motion
from wash_dishes.evidence_claims import proof_path
from wash_dishes.proof_review import UNLINKED
from wash_dishes.proofs import Proofs
from wash_dishes.store import stamp, utcnow

BOX = [.25, .25, .5, .5]


def picture(dish, marker=0):
    image = Image.new("RGB", (96, 64), "#676361")
    draw = ImageDraw.Draw(image)
    draw.ellipse((28, 18, 67, 45), fill=dish, outline="white", width=2)
    draw.point((1, 1), fill=(marker, 255, 0))
    buf = io.BytesIO()
    image.save(buf, "JPEG")
    return buf.getvalue()


def checked(folder, left="blue", late="blue"):
    folder.mkdir(parents=True)
    (folder / "left.jpg").write_bytes(picture(left))
    (folder / "late.jpg").write_bytes(picture(late))
    return {"box": BOX, "left_at": 100.0, "late_at": 140.0}


def test_worker_backfills_once_without_rerunning_motion(store, media, monkeypatch):
    Proofs(store.root, store, media, review=True)
    oid = store.create_obligation(None, [{"kind": "plate", "quantity": 1}], candidate=True)["id"]
    folder = store.root / "proofs" / str(oid)
    data = checked(folder) | {"reason": UNLINKED}
    (folder / "motion").mkdir()
    (folder / "motion" / "use-scores.json").write_text("{}")
    row = (oid, "vetoed", stamp(utcnow()), json.dumps(data))
    with store.conn:
        store.conn.execute("INSERT INTO proofs (obligation_id,status,created_at,data) VALUES (?,?,?,?)", row)

    def unexpected(*args, **kwargs):
        pytest.fail("An existing private motion packet must not be rebuilt")

    monkeypatch.setattr(proof_motion, "trace", unexpected)
    args = (store, None, None, None)
    assert proof_motion.pending_motion(store)
    target = folder / "continuity"
    assert proof_motion.inspect_withheld(*args) == [{"id": oid, "continuity_packet": str(target)}]
    original = (target / "review.json").stat().st_mtime_ns
    assert proof_motion.inspect_withheld(*args) == []
    assert not proof_motion.pending_motion(store)
    assert (target / "review.json").stat().st_mtime_ns == original
    assert target.stat().st_mode & 0o077 == 0
    assert proof_path(store.root, oid, "continuity/contact") is None
    assert tuple(store.conn.execute("SELECT obligation_id,status,created_at,data FROM proofs").fetchone()) == row
    assert store.obligation(oid)["resident_id"] is None


def test_changed_and_unchanged_crops_are_observations_and_gaps_stay_open(tmp_path, monkeypatch):
    folder = tmp_path / "checked"
    data = checked(folder, late="orange")
    original, replacement = picture("blue"), picture("orange")
    segments = [(100, 110, tmp_path / "1-000001.ts"), (130, 140, tmp_path / "1-000004.ts")]
    monkeypatch.setattr(proof_continuity, "retained_segments", lambda _: segments)

    def photos(segment, *, t0, t1, **kwargs):
        jpeg = original if segment == segments[0] else replacement
        return [(t0, jpeg), (t1 - 1, jpeg)]

    monkeypatch.setattr(proof_continuity, "decoded_photos", photos)
    result = proof_continuity.write_review(tmp_path, folder, data, tmp_path / "out")
    assert result["identity"] == "unverified"
    assert result["endpoints"]["state"] == "changed_or_obscured"
    assert result["recording_index_gaps"] == [{"start": 110, "end": 130, "kind": "recording_gap"}]
    assert result["indexed_seconds"] == 20
    assert result["largest_unobserved_seconds"] >= 20
    first, second = result["windows"]
    assert first["samples"][0]["state"] == "reference_like"
    assert second["samples"][0]["state"] == "changed_or_obscured"
    assert second["samples"][0]["source_offset_seconds"] == second["start"] - 130
    assert first["samples"][1]["state"] == second["samples"][1]["state"] == "repeated_picture"
    assert first["last_distinct_at"] == first["first_distinct_at"]
    assert (tmp_path / "out" / "contact.jpg").is_file()


def test_missing_or_stale_source_pictures_do_not_fill_the_interval(tmp_path, monkeypatch):
    folder = tmp_path / "checked"
    data = checked(folder)
    segments = [(100, 110, tmp_path / "1-000001.ts"), (130, 140, tmp_path / "1-000004.ts")]
    monkeypatch.setattr(proof_continuity, "retained_segments", lambda _: segments)

    def photos(segment, *, t0, t1, **kwargs):
        if segment == segments[0]:
            return []
        return [(t0 - 1, picture("blue")), (t1, picture("blue")), (t0, b"corrupt")]

    monkeypatch.setattr(proof_continuity, "decoded_photos", photos)
    result = proof_continuity.write_review(tmp_path, folder, data, tmp_path / "out")
    assert result["status"] == "unavailable"
    assert result["distinct_pictures"] == 0
    assert result["largest_unobserved_seconds"] == 40
    assert [win["status"] for win in result["windows"]] == ["source_unavailable", "source_unavailable"]


def test_long_review_limits_decode_and_samples_both_ends(tmp_path, monkeypatch):
    folder = tmp_path / "checked"
    data = checked(folder) | {"late_at": 10_100.0}
    segments = [(t, t + 10, tmp_path / f"1-{t:06}.ts") for t in range(100, 10_100, 10)]
    monkeypatch.setattr(proof_continuity, "retained_segments", lambda _: segments)
    requests = []

    def photos(segment, *, t0, t1, **kwargs):
        assert 0 < t1 - t0 <= proof_continuity.WINDOW_SECONDS
        requests.append(segment)
        return [(t0, picture("blue", marker=len(requests) * 7))]

    monkeypatch.setattr(proof_continuity, "decoded_photos", photos)
    result = proof_continuity.write_review(tmp_path, folder, data, tmp_path / "out")
    assert requests[:2] == [segments[0], segments[-1]]
    assert len(requests) == len(result["windows"]) == proof_continuity.MAX_WINDOWS
    assert result["distinct_pictures"] > 1
    assert result["largest_unobserved_seconds"] > 60
    assert all(w["samples"][0]["state"] in {"reference_like", "repeated_picture"} for w in result["windows"])


@pytest.mark.parametrize("patch", [
    {"box": None}, {"box": [1, 0, .0005, .25]}, {"late_box": [0, 1, .25, .0005]},
    {"left_at": None}, {"late_at": 99},
])
def test_no_dish_coordinates_or_interval_skips_video(tmp_path, monkeypatch, patch):
    folder = tmp_path / "checked"
    data = checked(folder) | patch
    monkeypatch.setattr(
        proof_continuity, "retained_segments", lambda _: pytest.fail("Missing case data must skip video")
    )
    result = proof_continuity.write_review(tmp_path, folder, data, tmp_path / "out")
    assert result["status"] == "unavailable" and result["identity"] == "unverified"
    assert result["reason"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="requires FFmpeg")
def test_retained_sample_time_seeks_to_actual_segment_picture(tmp_path):
    folder = tmp_path / "checked"
    data = checked(folder, left="orange", late="orange")
    buffer = tmp_path / "buffer"
    buffer.mkdir()
    path = buffer / "1-000001.ts"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=6:d=10",
         "-c:v", "mpeg2video", "-threads", "1", "-f", "mpegts", str(path)],
        check=True,
    )
    os.utime(path, (110, 110))
    last = buffer / "1-000002.ts"
    last.touch()
    os.utime(last, (120, 120))
    result = proof_continuity.write_review(buffer, folder, data, tmp_path / "out")
    window, = result["windows"]
    samples = [row for row in window["samples"] if row["state"] == "changed_or_obscured"]
    assert len(samples) > 1
    assert window["segment"] == path.name
    first = samples[0]
    assert window["start"] <= first["at"] < window["end"]
    hit, *_ = proof_continuity.decoded_photos((100, 110, path), fps=proof_continuity.FPS,
                                             t0=window["start"], t1=window["end"])
    assert first["source_offset_seconds"] == pytest.approx(hit[0] - 100)
