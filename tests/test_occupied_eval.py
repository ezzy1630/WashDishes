from datetime import timedelta
from pathlib import Path

import pytest

from wash_dishes.store import Store, parse_stamp, utcnow


@pytest.fixture
def occupied(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts/house_e2e"))
    import occupied_eval

    return occupied_eval


def test_holdout_keeps_whole_camera_positions_separate(occupied, tmp_path):
    activity = tmp_path / "activity.tsv"
    activity.write_text(
        "start\tend\n"
        "2026-11-19 12:00:00\t2026-11-19 12:04:00\n"
        "2026-11-20 12:00:00\t2026-11-20 12:04:00\n"
    )
    first = {"activity": str(activity), "covered": str(activity),
             "position": "view-a", "date": "2026-11-19", "split": "development"}
    second = first | {"date": "2026-11-20", "split": "holdout"}
    config = {"seed": 20, "seconds": 96, "strata": [first, second]}
    with pytest.raises(ValueError, match="whole date and camera position"):
        occupied.sample(config)
    config["strata"][1] = second | {"position": "view-b"}
    assert occupied.sample(config) == occupied.sample(config)


def test_scoring_distinguishes_missed_dish_from_correct_abstention(occupied):
    at = "2026-11-19T12:00:01-08:00"
    window = {"id": "holdout-1", "position": "view-b", "split": "holdout",
              "start": "2026-11-19T12:00:00-08:00", "end": "2026-11-19T12:03:00-08:00"}
    dish = {"window": window["id"], "at": at, "label": "dirty_left", "origin": "new",
            "source": "sheet.jpg", "review": "Checked against dense footage", "visible_after_deadline": True}
    truth = {"coverage": {window["id"]: "Reviewed full interval"}, "events": [
        dish | {"id": "a", "attribution": "known", "person": "P1"},
        dish | {"id": "b", "attribution": "unprovable"},
        dish | {"id": "c", "attribution": "unprovable"},
    ]}
    predictions = {"windows": [window], "obligations": [{"id": 1}, {"id": 2}],
                   "review_ids": [1, 2], "review_names": {"1": 7}}
    links = {"resident_labels": {"7": "P1"}, "links": [
        {"event": "a", "obligation": 1, "exact_object_review": "Same plate", "name_evidence": "move_only"},
        {"event": "b", "obligation": 2, "exact_object_review": "Same pan"},
    ]}
    result = occupied.score({"windows": [window]}, truth, predictions, links)["groups"]["holdout"]
    assert result["new_dirty_object_recall"] == result["review_recall"] == 2 / 3
    assert result["observed_deposit_recall"] == 0
    assert result["defensible_name_rate"] == 0
    assert result["unprovable_abstention_rate"] == 1
    assert result["counts"]["unprovable_abstention"] == 1
    links["links"][0]["name_evidence"] = "exact_use"
    result = occupied.score({"windows": [window]}, truth, predictions, links)["groups"]["holdout"]
    assert result["defensible_name_rate"] == 1


def test_recorded_review_includes_baseline_with_real_followup(occupied, tmp_path):
    from recorded import eligible_review_ids

    store = Store(tmp_path)
    try:
        item = store.create_obligation(None, [{"kind": "plate", "quantity": 1}],
                                       at=utcnow() - timedelta(days=1), timing_known=False,
                                       source="baseline", candidate=True)
        assert item["due_at"] is None
        assert eligible_review_ids(store, [item]) == []
        store.add_evidence(item["id"], "late", "late.jpg", "snapshot",
                           "Matching dish still visible after the deadline",
                           at=parse_stamp(item["followup_at"]))
        assert eligible_review_ids(store, [item]) == [item["id"]]
    finally:
        store.close()


def test_automatic_replay_counts_only_complete_use_proofs(occupied, tmp_path):
    from recorded import review_recording
    from test_proofs import FakeJudge, footage, found, late_dish
    from test_sequences import jpeg

    from wash_dishes.app import create_app
    from wash_dishes.config import Config
    from wash_dishes.proof_review import review
    from wash_dishes.proofs import Proofs

    app = create_app(Config(tmp_path / "data", workers=False))
    runtime = app.state.runtime
    try:
        worker = Proofs(runtime.store.root, runtime.store, runtime.media, review=True)
        oid = late_dish(runtime.store, runtime.media)["id"]
        def arrival(*args, **kwargs):
            frames = found(*args, **kwargs)
            frames['left']['jpeg'] = jpeg((90, 90, 90))
            return frames

        worker.run_once(arrival)
        review(runtime.store.root, runtime.store, FakeJudge(using=[.98, .97]), footage(5, 45))
        result = review_recording(tmp_path, tmp_path / "unused")
        assert result["counts"] == {"ready": 1}
        panels = result["cases"][0]["panels"]
        assert set(panels) == {"before", "using1", "using2", "late"}
        assert all((tmp_path / path).read_bytes().startswith(b"\xff\xd8") for path in panels.values())
        (worker.dir / str(oid) / "using2.jpg").unlink()
        with pytest.raises(ValueError, match="four retained panels"):
            review_recording(tmp_path, tmp_path / "unused")
    finally:
        runtime.stop()
        runtime.store.close()
