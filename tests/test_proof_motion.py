import json
from datetime import timedelta

import pytest
from test_proofs import found, late_dish
from test_sequences import jpeg

from wash_dishes import proof_motion, scheduled
from wash_dishes.__main__ import run_command
from wash_dishes.evidence_claims import proof_path
from wash_dishes.proof_review import HEAD_NAME, UNLINKED
from wash_dishes.proofs import Proofs
from wash_dishes.store import utcnow


def test_withheld_motion_retries_then_stays_private_and_expires(store, media, monkeypatch):
    tmp_path = store.root.parent
    monkeypatch.setenv("WASHDISHES_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WASHDISHES_DEMO", "0")
    proofs = Proofs(store.root, store, media)
    oid = late_dish(store, media)["id"]
    assert proofs.run_once(found) == oid
    with store.conn:
        store.conn.execute(
            "UPDATE proofs SET status='vetoed',data=json_set(data,'$.reason',?) WHERE obligation_id=?",
            (UNLINKED, oid),
        )
    saved = tuple(
        store.conn.execute("SELECT status,data FROM proofs WHERE obligation_id=?", (oid,)).fetchone()
    )
    (store.root / "models").mkdir(exist_ok=True)
    (store.root / "models" / HEAD_NAME).write_text('{"threshold":0.9}')
    calls = []

    def trace(root, item, data, model, output, device, *, sources, require_exclusive=None):
        assert root == store.root and item == oid
        output.mkdir()
        (output / "motion.jpg").write_bytes(b"private")
        calls.append(item)
        if len(calls) == 1:
            raise RuntimeError("model unavailable")
        sources["1-0001.ts", 10] = b"source picture"
        return {"frames": [1, 2], "stop": "end of footage"}

    def score(root, packet, model, output, device, *, sources, require_exclusive=None):
        assert sources == {("1-0001.ts", 10): b"source picture"}
        scores = {"candidates": [{"status": "scored", "use_score": 0.8}], "threshold": 0.9,
                  "minimum_frames": 3, "minimum_spacing_seconds": 3}
        (output / "use-scores.json").write_text(json.dumps(scores))
        return scores

    monkeypatch.setattr(proof_motion, "trace", trace)
    monkeypatch.setattr(proof_motion, "score_motion", score)
    assert not scheduled.proof_pending(store.root)
    assert scheduled.proof_pending(store.root, motion=True) == 1
    assert run_command(["review-proofs"]) == []
    args = ["review-proofs", "--motion-model-dir", str(tmp_path / "model"), "--device", "cpu"]
    target = store.root / "proofs" / str(oid) / "motion"
    assert run_command([*args, "--held-only"]) == []
    assert "model unavailable" in run_command(args)[0]["error"]
    assert not target.exists()
    assert run_command(args) == [{"id": oid, "motion_packet": str(target), "frames": 2, "scored": 1}]
    assert (target / "use-scores.json").is_file()
    assert run_command(args) == [] and not scheduled.proof_pending(store.root, motion=True)
    assert (
        tuple(store.conn.execute("SELECT status,data FROM proofs WHERE obligation_id=?", (oid,)).fetchone())
        == saved
    )
    assert proofs.items() == [] and store.obligation(oid)["resident_id"] is None
    assert proof_path(store.root, oid, "motion/motion") is None
    with pytest.raises(LookupError):
        proofs.image(oid)
    proofs.cleanup(utcnow() + timedelta(days=8))
    assert not target.exists()


@pytest.mark.parametrize(
    "previous,earlier,expected",
    [
        ("1-0002.ts", [9.25, 9.5], [10.25, 9.5, 9.25]),
        ("2-0002.ts", [9.25, 9.5], [10.25]),
        ("1-0001.ts", [9.25, 9.5], [10.25]),
        ("1-0002.ts", [7, 8], [10.25]),
    ],
)
def test_trace_stops_at_real_recording_gaps(tmp_path, monkeypatch, previous, earlier, expected):
    segments = [(0, 10, tmp_path / previous), (10, 20, tmp_path / "1-0003.ts")]
    monkeypatch.setattr(proof_motion, "retained_segments", lambda _: segments)

    def photos(segment, **_):
        return [(at, b"frame") for at in (earlier if segment[0] == 0 else [10.25])]

    monkeypatch.setattr(proof_motion, "decoded_photos", photos)
    frames = list(proof_motion.preceding(tmp_path, 10.5))
    assert [f[0] for f in frames] == expected
    assert [f[0] for f in frames if f[3]] == ([9.5] if len(expected) > 1 else [])


def test_stationary_target_never_loads_person_or_use_models(tmp_path):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / HEAD_NAME).write_text('{"threshold":0.9,"min_frames":3}')
    packet = {
        "anchor_box": [0.5, 0.5, 0.1, 0.1],
        "frames": [
            {"box": [0.501, 0.499, 0.1, 0.1], "at": 3, "image": "1.jpg"},
            {"box": [0.54, 0.54, 0.02, 0.02], "at": 4, "image": "2.jpg"},
        ],
    }
    result = proof_motion.score_motion(tmp_path, packet, tmp_path / "missing", tmp_path, "cpu")
    assert result["candidates"] == []
    assert result == json.loads((tmp_path / "use-scores.json").read_text())


def test_motion_does_not_join_across_a_missing_unsampled_actor(tmp_path, monkeypatch):
    from wash_dishes import proof_review, vision

    model_dir = tmp_path / "models"
    model_dir.mkdir()
    (model_dir / HEAD_NAME).write_text('{"threshold":0.9,"min_frames":3}')
    segment = "1-0001.ts"
    box = [0.4, 0.5, 0.1, 0.1]
    actor = {"box": [0.35, 0.2, 0.25, 0.4], "score": 0.9}
    source = {
        (segment, at): jpeg((int(at * 10), 30, 30))
        for at in (10.0, 10.25, 10.5)
    }

    class Detector:
        def people(self, picture):
            return [] if picture == source[segment, 10.25] else [actor]

    class Judge:
        def using(self, image):
            return 0.97

    monkeypatch.setattr(vision, "LocalVision", lambda *_, **kwargs: Detector())
    monkeypatch.setattr(proof_review, "Judge", lambda *_args, **_kwargs: Judge())
    packet = {
        "anchor_box": [0.7, 0.5, 0.1, 0.1],
        "frames": [
            {"at": at, "box": box, "source_segment": segment, "image": f"{n}.jpg"}
            for n, at in enumerate((10.5, 10.25, 10.0))
        ],
    }
    result = proof_motion.score_motion(tmp_path, packet, model_dir, tmp_path, "cpu", sources=source)
    assert [row["at"] for row in result["candidates"]] == [10.0, 10.5]
    assert [row["actor_run"] for row in result["candidates"]] == [1, 2]


def test_private_collage_requires_same_actor_and_source_pictures(tmp_path, monkeypatch):
    box = [0.4, 0.5, 0.1, 0.1]
    person = [0.35, 0.2, 0.25, 0.4]
    before, visible = jpeg((30, 30, 30)), jpeg((130, 80, 20))
    (tmp_path / "before.jpg").write_bytes(before)
    (tmp_path / "late.jpg").write_bytes(visible)
    packet = {"stop": "tracker lost the object", "before_at": 10, "late_at": 7230,
              "anchor_box": box, "late_box": box}
    base = {"status": "scored", "source_segment": "1-0001.ts", "box": box, "person_box": person}
    candidates = [base | {"at": at, "actor_run": actor, "use_score": score}
                  for at, actor, score in [(12, 1, 0.99), (16, 2, 0.97), (17.5, 2, 0.94)]]
    scored = {"candidates": candidates, "threshold": 0.9, "minimum_frames": 3, "minimum_spacing_seconds": 3}
    output = tmp_path / "motion"
    output.mkdir()
    called = []

    def photos(_, _packet, rows):
        called.append([row["at"] for row in rows])
        return {(row["source_segment"], row["at"]): visible for row in rows}

    monkeypatch.setattr(proof_motion, "_source_photos", lambda *_: {})
    proof_motion.write_private_review(tmp_path, tmp_path, packet, scored, output)
    assert not (output / "private-review.jpg").exists()
    monkeypatch.setattr(proof_motion, "_source_photos", photos)
    proof_motion.write_private_review(tmp_path, tmp_path, packet, scored, output)
    result = json.loads((output / "private-review.json").read_text())
    assert result["status"] == "private unverified"
    assert result["same_actor_frames_at_required_spacing"] == 1
    assert called == [[16, 17.5]]
    assert [row["at"] for row in result["selected"]] == [16, 17.5]
    assert (output / "private-review.jpg").read_bytes().startswith(b"\xff\xd8")
