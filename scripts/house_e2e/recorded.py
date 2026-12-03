"""Replay real kitchen segments through the same local workers used by the camera."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

from boot import local_network_only
from recordings import capture_time, decoded_frames, gaps, indexed_segments, window_segments

from wash_dishes import league
from wash_dishes.alignment import ViewAlignment
from wash_dishes.store import stamp, utcnow
from wash_dishes.vision import box_iou


def load_plan(path: Path) -> dict:
    plan = json.loads(path.read_text())
    if not plan.get("windows"):
        raise ValueError("One or more recorded windows are required")
    return plan


def eligible_review_ids(store, obligations: list[dict]) -> list[int]:
    weeks = {league.week_bounds(now=capture_time(row["followup_at"] or row["due_at"]))["start"]
             for row in obligations if row["followup_at"] or row["due_at"]}
    return sorted({
        row["id"] for week in weeks
        for row in league.left_out(store, *league.week_times(league.week_bounds(week)))
    })


def replay(app, plan: dict, *, current_week=False, trace_proofs=False) -> dict:
    runtime = app.state.runtime
    store = runtime.store
    root = store.root
    if store.obligations(history=True) or any(runtime.media.buffer.iterdir()):
        raise ValueError("Recorded replay requires an empty store and buffer")
    if trace_proofs and runtime.proofs.finished != "review":
        raise ValueError("Automatic proof replay requires held use review")

    for source in Path(plan["models"]).iterdir():
        if source.is_file():
            (root / "models" / source.name).symlink_to(source.resolve())
    fps = float(plan.get("fps", 1))
    if not 0 < fps <= 10:
        raise ValueError("Replay fps must be between 0 and 10")
    store.set_settings({
        "deadline_minutes": plan.get("deadline_minutes", 120),
        "dataset_enabled": False,
        "auto_attribute": False,
    })
    engine = runtime.local_vision()
    if not engine.status()["ready"]:
        raise RuntimeError(engine.status()["message"])
    windows = sorted(plan["windows"], key=lambda value: capture_time(value["start"]))
    if len({window["id"] for window in windows}) != len(windows):
        raise ValueError("Window identifiers must be unique")
    if any(capture_time(left["end"]) > capture_time(right["start"])
           for left, right in zip(windows, windows[1:])):
        raise ValueError("Replay windows must not overlap")
    shift = timedelta()
    if current_week:
        delta = utcnow() - timedelta(minutes=1) - capture_time(windows[-1]["end"])
        # Store timestamps have second precision. Preserve the original frame's
        # alignment to a segment boundary instead of rounding it into a gap.
        shift = timedelta(seconds=delta // timedelta(seconds=1))
    if current_week and league.week_bounds(now=capture_time(windows[0]["start"]) + shift)["start"] != league.week_bounds()["start"]:
        raise ValueError("The complete acceptance sequence must fit in the current house week")

    # Copy the buffered clips with capture-time mtimes, just as the recorder
    # does. The real arrival, story, and media workers then decode those files.
    samples = []
    for window in windows:
        start, end = (capture_time(window[key]) for key in ("start", "end"))
        segments = indexed_segments(Path(window["index"]), Path(window["footage"]))
        selected = window_segments(segments, start, end)
        available = [entry for entry in selected if entry.path.is_file()]
        if not available:
            raise ValueError(f"No local clips for {window['id']}")
        for entry in available:
            target = runtime.media.buffer / entry.path.name
            modified = (entry.end + shift).timestamp()
            if target.exists() and abs(target.stat().st_mtime - modified) > 0.01:
                raise ValueError(f"Conflicting segment timestamp for {target.name}")
            if not target.exists():
                shutil.copyfile(entry.path, target)
                os.utime(target, (modified, modified))
        samples.append((window, available, gaps(segments, start, end)))

    report = {"initial_obligations": 0, "deadline_minutes": store.settings()["deadline_minutes"],
              "fps": fps, "time_shift_seconds": shift.total_seconds(), "windows": []}
    generation = 0
    for window, segments, missing in samples:
        start, end = (capture_time(window[key]) for key in ("start", "end"))
        print(f"Replaying {window['id']}", flush=True)
        areas = json.loads(Path(window["areas"]).read_text())
        store.set_settings({"areas": areas})
        # A supplied reference is part of the camera calibration for this
        # window. Otherwise the first recorded frame confirms the supplied map.
        reference = root / "view-reference.npy"
        reference.unlink(missing_ok=True)
        reference.with_name("view-reference-anchor.npz").unlink(missing_ok=True)
        if window.get("reference"):
            reference_source = Path(window["reference"])
            shutil.copyfile(reference_source, reference)
            anchor = reference_source.with_name("view-reference-anchor.npz")
            if anchor.is_file():
                shutil.copyfile(anchor, reference.with_name(anchor.name))
        runtime.alignment = ViewAlignment(reference)
        previous = None
        next_trace = start + shift
        aligned_at = None
        counts = Counter()
        first_frame = None
        for entry in segments:
            for source_at, jpeg in decoded_frames(entry, fps):
                if not start <= source_at < end:
                    continue
                at = source_at + shift
                if previous and at <= previous:
                    continue
                if previous is None or (at - previous).total_seconds() > max(3, 2 / fps):
                    if generation:
                        with store.lock, store.conn:
                            store._event(None, "observation_gap", "Recorded replay restarted after a footage gap", at=at)
                    generation += 1
                    engine.reset_observations()
                    runtime.inventory.reset()
                    counts["stream_starts"] += 1
                previous = at
                first_frame = first_frame or at
                counts["decoded_frames"] += 1
                analysis = engine.analyze(jpeg)
                if aligned_at is None or (at - aligned_at).total_seconds() >= 2:
                    aligned_at = at
                    if not runtime.alignment.has_reference:
                        if not runtime.alignment.set_reference(jpeg):
                            raise RuntimeError(f"Cannot confirm initial view in {window['id']}")
                    correction = runtime.alignment.observe(jpeg, now=at.timestamp(),
                        people=sum(item["kind"] == "person" for item in analysis["detections"]))
                    if correction:
                        runtime.inventory.shift(*correction)
                shifted = runtime.areas(store.settings())
                looked = []

                def detect(area):
                    found = engine.detect_area(area)
                    looked.extend(found)
                    return found

                if runtime.alignment.settled:
                    counts["aligned_frames"] += 1
                    runtime.inventory.process(analysis, engine.last_image, jpeg, shifted, str(generation), at, detect)
                    runtime.proofs.refresh_waiting(jpeg, runtime.inventory.listing(), at)
                    store.scan_deadlines(now=at)
                runtime._remember_frame(at, analysis["detections"], looked, shifted)
                if trace_proofs and at >= next_trace:
                    runtime.journal.flush()
                    runtime.proofs.run_once(runtime._find_putdown, check=runtime.proofs.check, now=at)
                    next_trace = at + timedelta(seconds=20)
        if previous is None:
            raise ValueError(f"No decoded frames inside {window['id']}")
        runtime.journal.flush()
        if trace_proofs:
            # Drain the same eligible queue at the recording clock. Stop if a
            # time-limited search defers with no new cursor or fresh late photo.
            seen = set()
            while (candidate := runtime.proofs.candidate(previous)) is not None:
                prior = store.conn.execute("SELECT status,data FROM proofs WHERE obligation_id=?",
                                           (candidate["id"],)).fetchone()
                state = (candidate["id"], candidate["late_id"], tuple(prior) if prior else None)
                if state in seen:
                    break
                seen.add(state)
                runtime.proofs.run_once(runtime._find_putdown, check=runtime.proofs.check, now=previous)
        if plan.get("evidence_workers", True):
            for _ in range(len(store.obligations(history=True)) + 1):
                if runtime.filmstrips.run_once(now=previous) is None:
                    break
            for oid in runtime.stories.candidates(now=previous, limit=len(store.obligations(history=True))):
                runtime.stories.generate(oid, now=previous)
            runtime.media.flush_event_clips()
        report["windows"].append({
            "id": window["id"], "position": window["position"], "start": stamp(start), "end": stamp(end),
            "first_frame": stamp(first_frame - shift), "last_frame": stamp(previous - shift),
            "gaps": [[stamp(left), stamp(right)] for left, right in missing],
            "alignment": runtime.alignment.state, **counts,
        })
    report["as_of"] = stamp(previous + timedelta(seconds=1))
    report["obligations"] = store.obligations(history=True, now=previous)
    report["review_ids"] = eligible_review_ids(store, report["obligations"])
    # Fresh replays have no identity enrollment or prior household decisions.
    report["review_names"] = {}
    with store.lock:
        report["arrival_jobs"] = [dict(row) for row in store.conn.execute("SELECT * FROM filmstrip_jobs")]
        report["story_jobs"] = [dict(row) for row in store.conn.execute("SELECT * FROM dish_story_jobs")]
    return report


def recorded_fixture(app, plan: dict, report: dict) -> dict:
    """Register only pseudonymous test accounts and pass worker output to the browser."""
    store = app.state.runtime.store
    if not report["obligations"]:
        raise RuntimeError("The recorded workers produced no dish records")
    cases = plan["cases"]
    if sorted(case["action"] for case in cases) != ["name", "skip"]:
        raise ValueError("Require a reviewed name case and a reviewed abstention case")
    matched = []
    shift = timedelta(seconds=report["time_shift_seconds"])
    for case in cases:
        if not case.get("review") or not case.get("sources") or not all(Path(p).is_file() for p in case["sources"]):
            raise ValueError("Each acceptance case requires a human review and source frame references")
        if case["action"] == "name" and case.get("basis") not in ("visible_use", "firsthand"):
            raise ValueError("Naming needs reviewed visible use or documented firsthand evidence")
        if case["action"] == "skip" and case.get("basis") not in ("occlusion", "move_only", "recording_gap"):
            raise ValueError("Skipping needs a documented reason the user's identity is unprovable")
        start, end = (capture_time(case[key]) + shift for key in ("from", "to"))
        candidates = [
            item["id"] for item in report["obligations"]
            if item["id"] in report["review_ids"] and item["source"] in ("vision", "baseline")
            and item["box"] and box_iou(item["box"], case["box"]) >= 0.3
            and start <= capture_time(item["created_at"]) <= end
        ]
        if len(candidates) != 1:
            raise RuntimeError(f"{case['action']} requires one eligible recorded dish; matched {candidates}")
        detail = {"action": case["action"], "basis": case["basis"], "obligation": candidates[0]}
        if case["action"] == "name":
            detail["points"] = case["points"]
            if case["basis"] == "visible_use":
                detail["replayed_use_at"] = stamp(capture_time(case["use_at"]) + shift)
                if "use_box" in case:
                    detail["use_box"] = case["use_box"]
        matched.append(detail)
    if len({case["obligation"] for case in matched}) != 2:
        raise ValueError("Acceptance cases must be distinct objects")
    residents = {actor: store.add_resident(actor.title())["id"] for actor in ("wren", "theo", "milo")}
    as_of = capture_time(report["as_of"])
    week = league.week_bounds(now=as_of)
    return {"residents": residents, "cases": matched, "week": week["start"],
            "house_api": hasattr(app.state, "house")}


def record(plan_path: Path, output: Path, trace_proofs: bool) -> None:
    from wash_dishes.app import create_app
    from wash_dishes.config import Config

    sys.addaudithook(local_network_only)
    os.umask(0o077)
    if trace_proofs:
        os.environ["WASHDISHES_PROOF_REVIEW"] = "1"
    app = create_app(Config(output / "data", workers=False, password="recorded-local"))
    try:
        report = replay(app, load_plan(plan_path), trace_proofs=trace_proofs)
        (output / "replay.json").write_text(json.dumps(report, indent=2) + "\n")
    finally:
        app.state.runtime.stop()
        app.state.store.close()


def review_recording(output: Path, model: Path) -> dict:
    from wash_dishes.evidence_claims import proof_panels, proof_path
    from wash_dishes.journal import Journal
    from wash_dishes.proof_review import Judge, footage_moments, load_head, review
    from wash_dishes.store import Store

    root = output / "data"
    store = Store(root)
    try:
        errors = {}
        if store.conn.execute("SELECT 1 FROM proofs WHERE status='review' LIMIT 1").fetchone():
            head = load_head(root)
            if head is None:
                raise ValueError("The recorded model set has no adopted use-review head")
            judge = Judge(model, head)
            with Journal(root / "journal.db") as journal:
                reviews = review(root, store, judge, footage_moments(journal, root / "buffer"))
            errors = {row["id"]: row["error"] for row in reviews if "error" in row}
        cases = []
        for row in store.conn.execute("""SELECT o.id,p.status,p.data FROM obligations o
                LEFT JOIN proofs p ON p.obligation_id=o.id ORDER BY o.id"""):
            data = json.loads(row["data"] or "{}")
            item = {"id": row["id"], "status": row["status"] or "no_proof_attempt"}
            if reason := errors.get(row["id"]) or data.get("reason"):
                item["reason"] = reason
            if verdict := data.get("review"):
                item["scores"] = verdict.get("scores", {})
            if row["status"] == "ready":
                panels = {key: proof_path(root, row["id"], key) for key, *_ in proof_panels(data)}
                if (not data.get("review", {}).get("passed") or set(panels) != {"before", "using1", "using2", "late"}
                        or not all(panels.values())):
                    raise ValueError(f"Ready proof {row['id']} lacks a passed review or four retained panels")
                item["panels"] = {key: str(path.relative_to(output)) for key, path in panels.items()}
            cases.append(item)
        return {"counts": dict(Counter(case["status"] for case in cases)), "cases": cases}
    finally:
        store.close()


def main() -> None:
    from multiprocessing import get_context

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("output", type=Path, help="New directory for the replay database, files and report")
    parser.add_argument("--auto-proof-model", type=Path, help="Trace arrivals and check use with these local Qwen weights")
    args = parser.parse_args()
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=False)
    if args.auto_proof_model is None:
        record(args.plan, args.output, False)
        return
    # Release the detector and CLIP process before loading the use model,
    # matching the scheduled reviewer's memory budget on the Jetson.
    worker = get_context("spawn").Process(target=record, args=(args.plan, args.output, True))
    worker.start()
    worker.join()
    if worker.exitcode:
        raise SystemExit(f"Recorded proof tracing exited with status {worker.exitcode}")
    sys.addaudithook(local_network_only)
    result = review_recording(args.output, args.auto_proof_model)
    (args.output / "auto-proof.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
