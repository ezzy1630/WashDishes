from __future__ import annotations

import argparse
from pathlib import Path

from .config import Config


def main(argv=None) -> None:
    run_command(argv)


def run_command(argv=None, *, require_exclusive=None) -> dict | list | None:
    parser = argparse.ArgumentParser(description="Run Dish watch on this machine.")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--demo", action="store_true", help="Use a separate data root and illustrative events")
    serve.add_argument("--port", type=int, default=8787)
    serve.add_argument("--tunnel-port", type=int, default=8788, help="House-only loopback listener for cloudflared")
    serve.add_argument("--host", default="127.0.0.1", help="Loopback by default; use Tailscale Serve for remote access")
    serve.add_argument("--external-analysis", action="store_true", help="Keep inference in the separate analysis process")
    sub.add_parser("record", help="Record the camera only, as its own service, so app restarts never cut footage")
    sub.add_parser("analyze", help="Analyze the external recorder's stream without serving HTTP")
    sub.add_parser("access-key", help="Print the generated household key locally")
    models = sub.add_parser("models", help="Explicit one-time local model preparation")
    models.add_argument("kind", choices=("faces", "dishes", "teacher", "verifier", "all"), default="all", nargs="?")
    sub.add_parser("check", help="Check local readiness without connecting to the camera")
    dataset = sub.add_parser("dataset", help="Export labeled kitchen frames in YOLO format")
    dataset.add_argument("action", choices=("export", "summary"))
    train = sub.add_parser("train", help="Fine-tune a detector on the labeled kitchen frames")
    train.add_argument("--epochs", type=int, default=80)
    train.add_argument("--imgsz", type=int, default=1280)
    train.add_argument("--batch", type=int, default=4)
    train.add_argument("--device", default=None, help="CUDA index, mps, or cpu; detected automatically")
    train.add_argument("--with-teacher", action="store_true", help="Also train on unreviewed teacher boxes")
    evaluate = sub.add_parser("evaluate", help="Replay recorded footage through the pipeline and score it against hand-labeled truth")
    evaluate.add_argument("truth", help="Truth JSON: from, to, and the dish changes per area visit")
    evaluate.add_argument("--footage", help="Folder of recorded .ts segments covering the window")
    evaluate.add_argument("--reuse", default=None, help="Score the predictions in an earlier report instead of replaying")
    evaluate.add_argument("--fps", type=float, default=2.0)
    evaluate.add_argument("--detector", default=None, help="Detector to evaluate instead of the current one")
    evaluate.add_argument("--dish-detector", default=None, help="Kitchen-trained detector for the per-area pass")
    evaluate.add_argument("--out", default=None, help="Write the full report here")
    evaluate.add_argument("--no-verify", action="store_true", help="Leave out the second look at new dishes")
    evaluate.add_argument("--verify-threshold", type=float, default=None, help="Override the second look's threshold; 0 scores without dropping")
    teach = sub.add_parser("teach", help="Pre-box unlabeled training frames with the offline teacher model")
    teach.add_argument("--footage", help="Folder of recorded .ts segments to sample extra frames from first")
    teach.add_argument("--every", type=float, default=60, help="Seconds between sampled frames")
    teach.add_argument("--skip", action="append", default=[], metavar="START/END", help="ISO time range to leave out, such as an evaluation window")
    learning = sub.add_parser("learn-nightly", help="Quiet-hour, consensus-only learning; skips while the camera is active")
    learning.add_argument("--expect-database", type=Path, help="Require this existing household database")
    improve = sub.add_parser("improve", help="Weekly: retrain the kitchen detector and adopt it only if it scores better on recorded truth")
    improve.add_argument("--truth", required=True, action="append", help="Truth JSON for an evaluation window; repeat with --footage for more periods")
    improve.add_argument("--footage", required=True, action="append", help="Recorded segments covering that truth window, in the same order")
    improve.add_argument("--epochs", type=int, default=40)
    improve.add_argument("--force", action="store_true", help="Run even with few newly labeled frames")
    sub.add_parser("rollback-detector", help="Go back to the kitchen detector in use before the last adoption")
    sub.add_parser("fit-identity", help="Relearn identity cue weights from confirmed names; adopted only if more accurate")
    sub.add_parser("add-faces", help="Add face cues to saved sightings from their person crops and put-down clips")
    verifier = sub.add_parser("train-verifier", help="Retrain the kitchen probe from people's answers about detections; adopted only if it holds up")
    verifier.add_argument("--holdout", action="append", default=[], metavar="TRUTH_JSON", help="Keep this evaluation window's frames out of training")
    verifier.add_argument("--frames", action="store_true", help="Retrain the general probe over the labeled frames instead (loads the detector and CLIP: stop live analysis first)")
    repair = sub.add_parser("repair-left-out", help="Restore observed left-out dismissals and close stale camera episodes")
    repair.add_argument("--since", help="Recover auto-dismissals deposited since this local date (YYYY-MM-DD); stale opens have no date cutoff")
    repair.add_argument("--dry-run", action="store_true", help="Print proposed changes without changing records")
    review = sub.add_parser("review-proofs", help="Look for visible use in retained footage with a local vision-language model")
    review.add_argument("--model-dir", help="Qwen3.5-2B folder (default: <data dir>/vlm/qwen3.5-2b)")
    review.add_argument("--motion-model-dir", type=Path, help="Local SAM 2 video model for private follow-up on withheld cases")
    review.add_argument("--device", help="cuda or cpu (default: cuda when available)")
    review.add_argument("--pending", action="store_true", help="Only check: exit 0 when a proof is held for review, 1 otherwise (for systemd ExecCondition)")
    transfer = sub.add_parser("review-transfers", help="Trace unseen departures across retained footage for private operator review")
    transfer.add_argument("--model-dir", required=True, type=Path, help="Local SAM 2 video model directory")
    transfer.add_argument("--device", choices=("cuda", "cpu"))
    activity = sub.add_parser("review-activity", help="Find earlier handling around the two retained cleanup sightings")
    activity.add_argument("--model-dir", required=True, type=Path)
    activity.add_argument("--encoder", required=True, type=Path)
    activity.add_argument("--head", required=True, type=Path)
    activity.add_argument("--device", choices=("cuda", "cpu"))
    activity.add_argument("--as-of", help="Use the original recording clock for an offline replay")
    reset = sub.add_parser("league-reset-start", help="Start the league this week and remove pre-start frozen results")
    reset.add_argument("--dry-run", action="store_true", help="Print proposed changes without changing the database")
    from .scheduled import JOBS
    job = sub.add_parser("scheduled-job", help="Run one scheduled household job and write its operator receipt")
    job.add_argument("--expect-database", type=Path, required=True)
    job.add_argument("--interrupted", action="store_true", help="Complete systemd cleanup after the service exits")
    job.add_argument("job", choices=JOBS)
    job.add_argument("job_args", nargs=argparse.REMAINDER)
    manifest = sub.add_parser('installation-manifest', help='Record code, models, calibration, units and frontend in the private data root')
    manifest.add_argument('--units', type=Path, required=True)
    manifest.add_argument('--frontend-revision', help='The independently verified deployed Vercel revision or deployment ID')
    restore = sub.add_parser('restore-copy', help='Restore a disconnected private copy from an existing staged backup')
    restore.add_argument('source', type=Path, help='Backup base containing live/ and any proof review model files')
    restore.add_argument('destination', type=Path, help='New isolated data base directory')
    args = parser.parse_args(argv)
    if args.command == 'restore-copy':
        from .installation import restore_copy
        print(restore_copy(args.source, args.destination))
        return None
    try:
        config = Config.environment(demo=getattr(args, "demo", False), external_analysis=getattr(args, "external_analysis", False))
        if args.command in ('learn-nightly', 'scheduled-job'):
            config.existing_database(args.expect_database)
    except ValueError as error:
        parser.error(str(error))
    if args.command == 'installation-manifest':
        from .installation import manifest as record_manifest
        print(record_manifest(config, units=args.units, frontend_revision=args.frontend_revision))
        return None
    if args.command == 'scheduled-job':
        import json

        from .scheduled import interrupted, run_scheduled
        if args.interrupted:
            interrupted(config.root, args.job)
        else:
            receipt = run_scheduled(config, args.job, expected=args.expect_database, command_args=args.job_args, execute=run_command)
            print(json.dumps(receipt))
            if receipt['status'] in ('failed', 'partial'):
                raise SystemExit(1)
        return None
    if args.command == "league-reset-start":
        import json
        import sqlite3

        from .league import reset_start
        # Require an existing database; even a dry run must not prepare directories,
        # migrate schemas, initialize settings or create a new empty history.db.
        database = (config.root / 'history.db').resolve()
        mode = 'ro' if args.dry_run else 'rw'
        conn = sqlite3.connect(database.as_uri() + '?mode=' + mode, uri=True, timeout=10)
        try:
            print(json.dumps(reset_start(conn, dry_run=args.dry_run), indent=2))
        finally:
            conn.close()
        return
    config.prepare()
    if args.command == "serve":
        import uvicorn

        from .app import create_app
        if config.demo:
            print("Isolated demo at http://127.0.0.1:%s — access key: demo" % args.port)
        else:
            print("Dish watch at http://127.0.0.1:%s — run 'washdishes access-key' for the household key." % args.port)
        import asyncio
        from contextlib import ExitStack

        if args.port == args.tunnel_port:
            parser.error('--port and --tunnel-port must be different')
        # Both sockets feed one app/store/scheduler. Do not enable Uvicorn proxy
        # rewriting: limiter identity on the private listener is the actual peer.
        with ExitStack() as stack:
            tailnet = stack.enter_context(uvicorn.Config(None, host=args.host, port=args.port, log_level='warning').bind_socket())
            tunnel = stack.enter_context(uvicorn.Config(None, host='127.0.0.1', port=args.tunnel_port, log_level='warning').bind_socket())
            server = uvicorn.Server(uvicorn.Config(create_app(config, house_tunnel_port=args.tunnel_port),
                proxy_headers=False, log_level='warning'))
            asyncio.run(server.serve(sockets=[tailnet, tunnel]))
    elif args.command == 'analyze':
        from .service_runtime import run_analysis
        run_analysis(config)
    elif args.command == "record":
        import signal
        import threading

        from .camera import Camera
        from .media import Media
        from .store import Store
        store = Store(config.root)
        camera = Camera(config.root, store, Media(config.root, store), role="record")
        stopping = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stopping.set())
        signal.signal(signal.SIGINT, lambda *_: stopping.set())
        camera.start()
        print("Recording the kitchen camera into %s" % camera.media.buffer, flush=True)
        try:
            last = None
            while not stopping.wait(60):
                if camera.message != last:
                    print(camera.message, flush=True)
                    last = camera.message
        finally:
            camera.stop()
            store.close()
    elif args.command == "repair-left-out":
        import json
        import os
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from .store import Store
        since = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=ZoneInfo(os.getenv("WASHDISHES_TIMEZONE", "America/Los_Angeles"))) if args.since else None
        store = Store(config.root)
        try:
            print(json.dumps(store.repair_left_out(since=since, dry_run=args.dry_run), indent=2))
        finally:
            store.close()
    elif args.command == "access-key":
        from .security import Access
        Access(config.root, config.password)
        if config.password:
            print("The access key is supplied by WASHDISHES_ACCESS_KEY; it is not printed.")
        else:
            print((config.root / "access-key").read_text().strip())
    elif args.command == "models":
        from .model_setup import prepare_detector, prepare_faces, prepare_teacher
        if args.kind == "teacher":
            print("Teacher ready:", prepare_teacher(config.root))
            return
        if args.kind == "verifier":
            from .model_setup import prepare_verifier
            print("Second-look model ready:", prepare_verifier(config.root))
            return
        if args.kind in ("faces", "all"):
            prepare_faces(config.root)
        if args.kind in ("dishes", "all"):
            prepare_detector(config.root)
        print("Model preparation complete. Enable local vision in Setup.")
    elif args.command in ("dataset", "train", "teach"):
        import json

        from .dataset import Dataset
        from .store import Store
        store = Store(config.root)
        data = Dataset(config.root, store)
        if args.command == "dataset" and args.action == "summary":
            print(json.dumps(data.summary(), indent=2))
        elif args.command == "dataset":
            print("Exported:", data.export())
        elif args.command == "teach":
            from datetime import datetime

            from .model_setup import TEACHER_NAME
            from .vision import LocalVision
            if args.footage:
                skip = [tuple(datetime.fromisoformat(part) for part in window.split("/")) for window in args.skip]
                print("Sampled frames:", data.sample_footage(args.footage, every=args.every, skip=skip))
                print("Held out for evaluation:", data.hold_out(skip))
            teacher = LocalVision(config.root, config.root / "models" / TEACHER_NAME)
            # The counter band again at full resolution, as live analysis does.
            print("Pre-boxed frames:", data.prelabel(lambda jpeg: teacher.analyze(jpeg, focus=[0.0, 0.45, 1.0, 0.55])["detections"]))
        else:
            from .model_setup import train_detector
            result = train_detector(config.root, data.export(include_teacher=args.with_teacher), epochs=args.epochs, imgsz=args.imgsz, batch=args.batch, device=args.device)
            print(json.dumps(result, indent=2))
            print("Compare map50: higher is better. Score it with evaluate --dish-detector", result["model"], "and, if it helps, copy it to models/dishes-kitchen.pt")
        store.close()
    elif args.command == "evaluate":
        import json

        from .evaluation import evaluate
        from .store import Store
        store = Store(config.root)
        if not args.footage and not args.reuse:
            raise SystemExit("Give --footage to replay, or --reuse to score an earlier report.")
        report = evaluate(config, store, Path(args.truth), Path(args.footage) if args.footage else None, fps=args.fps,
                          detector=Path(args.detector) if args.detector else None,
                          dish_detector=Path(args.dish_detector) if args.dish_detector else None, reuse=Path(args.reuse) if args.reuse else None,
                          out=Path(args.out) if args.out else None, verify=not args.no_verify, verify_threshold=args.verify_threshold)
        store.close()
        if args.out:
            Path(args.out).write_text(json.dumps(report, indent=1))
        summary = {key: report[key] and {k: v for k, v in report[key].items() if k not in ("missed", "extra")} for key in ("changes", "left_out", "deployed_left_out")}
        print(json.dumps(summary, indent=1))
    elif args.command == "review-activity":
        import json

        from .proof_activity import review_activity
        from .store import Store, parse_stamp
        store = Store(config.root)
        try:
            result = review_activity(store, args.model_dir, args.encoder, args.head, args.device,
                                     now=parse_stamp(args.as_of) if args.as_of else None)
            print(json.dumps(result, indent=2))
            return result
        finally:
            store.close()
    elif args.command == "review-transfers":
        import json

        from .proof_transfer import review_transfers
        from .store import Store
        store = Store(config.root)
        try:
            result = review_transfers(store, args.model_dir, args.device)
            print(json.dumps(result, indent=2))
            return result
        finally:
            store.close()
    elif args.command == "review-proofs":
        import json

        from .journal import Journal
        from .journal_replay import ProofJournal
        from .proof_motion import inspect_withheld, pending_motion
        from .proof_review import Judge, footage_moments, load_head, review
        from .proof_transfer import MaskTracker, review_transfers
        from .scheduled import observation_queue
        from .store import Store
        store = Store(config.root)
        try:
            exists = store.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='proofs'").fetchone()
            pending = exists and store.conn.execute("SELECT count(*) FROM proofs WHERE status='review'").fetchone()[0]
            motion_count = len(pending_motion(store)) if exists and args.motion_model_dir else 0
            transfers, activity = observation_queue(store) if args.motion_model_dir else ([], [])
            encoder, activity_head = (config.root/'models'/name for name in ('encoder6-fp32.onnx', 'three-head.npz'))
            if args.pending:
                if args.motion_model_dir:
                    print(f"{motion_count} withheld proofs awaiting private motion review")
                    print(f"{len(transfers)} disappearances awaiting private transfer review")
                    print(f"{len(activity)} cleanup cards awaiting handling review")
                print(f"{pending or 0} proofs held for review")
                raise SystemExit(0 if pending or motion_count or transfers or activity else 1)
            if not (pending or motion_count or transfers or activity):
                print(json.dumps({"reviewed": 0}))
                return []
            head = load_head(config.root)
            result = []
            if head is None and (pending or motion_count) and not (transfers or activity):
                raise SystemExit("No adopted head (models/proof-review-head.json); held proofs stay held.")
            if head is None and (pending or motion_count):
                result.append({'error': 'Missing personal review head; held proofs remain queued.'})
            model = Path(args.model_dir) if args.model_dir else config.root.parent / "vlm" / "qwen3.5-2b"
            if pending and head is not None:
                find_moved_origin = None
                if args.motion_model_dir:
                    from .config import monitoring_areas
                    from .proof_move import find_chain

                    areas = monitoring_areas(store.settings())

                    def find_moved_origin(data, before, left):
                        if require_exclusive is not None:
                            require_exclusive()
                        tracker = MaskTracker(args.motion_model_dir, args.device)
                        return find_chain(config.root / "buffer", journal, tracker, areas, data, before, left)

                with Journal(config.root / "journal.db") as journal:
                    judge = Judge(model, head, device=args.device, require_exclusive=require_exclusive)
                    result = review(config.root, store, judge, footage_moments(ProofJournal(journal), config.root / "buffer"),
                                    find_moved_origin=find_moved_origin)
                del judge
            if motion_count and head is not None:
                result.extend(inspect_withheld(store, args.motion_model_dir, model, args.device, require_exclusive=require_exclusive))
            if transfers:
                result.extend(review_transfers(store, args.motion_model_dir, args.device, require_exclusive=require_exclusive))
            if activity:
                from .proof_activity import review_activity
                result.extend(review_activity(store, args.motion_model_dir, encoder, activity_head, args.device,
                                              require_exclusive=require_exclusive))
            print(json.dumps(result, indent=1))
            return result
        finally:
            store.close()
    elif args.command == "learn-nightly":
        import json

        from .learning_nightly import nightly
        from .store import Store
        store = Store(config.root)
        try:
            result = nightly(store)
            print(json.dumps(result, indent=1))
            return result
        finally:
            store.close()
    elif args.command == "train-verifier":
        import json
        from datetime import datetime

        from .store import Store
        from .verifier import refit_kitchen
        store = Store(config.root)
        windows = [(datetime.fromisoformat(t["from"]), datetime.fromisoformat(t["to"])) for t in (json.loads(Path(p).read_text()) for p in args.holdout)]
        try:
            if not args.frames:
                print(json.dumps(refit_kitchen(config.root, store, holdout=windows), indent=1))
                return
            from .config import monitoring_areas
            from .inventory import START_SCORE
            from .verifier import Embedder, refit
            from .vision import LocalVision
            areas = monitoring_areas(store.settings())
            region = [min(a["box"][0] for a in areas), min(a["box"][1] for a in areas)]
            region += [max(a["box"][0] + a["box"][2] for a in areas) - region[0], max(a["box"][1] + a["box"][3] for a in areas) - region[1]]
            vision = LocalVision(config.root)

            def detect(jpeg: bytes):
                # The same per-area pass as live analysis, so its mistakes are the ones to learn.
                vision.analyze(jpeg)
                return vision.last_image, [d for d in vision.detect_region(region) if d["score"] >= START_SCORE]
            print(json.dumps(refit(config.root, store, detect, Embedder(config.root), holdout=windows), indent=1))
        finally:
            store.close()
    elif args.command in ("improve", "rollback-detector", "fit-identity"):
        import json

        from .store import Store
        store = Store(config.root)
        try:
            if args.command == "fit-identity":
                from .house_suggestions import refresh
                from .identity_fit import refit
                result = refit(store) | {'house_naming': refresh(store)}
                print(json.dumps(result, indent=1))
                return result
            elif args.command == "rollback-detector":
                from .improve import rollback
                rollback(config.root, store)
                print("Rolled back. Restart the service to load it.")
            else:
                import hashlib

                from .dataset import Dataset
                from .evaluation import evaluate, evaluate_frames
                from .improve import combine
                from .improve import improve as run
                from .model_setup import train_detector
                if len(args.truth) != len(args.footage):
                    raise SystemExit("Give one --footage for each --truth.")
                periods = [(Path(t), Path(f)) for t, f in zip(args.truth, args.footage)]
                truth_id = hashlib.sha256(b"".join(t.read_bytes() for t, _ in periods)).hexdigest()
                data = Dataset(config.root, store)
                result = run(config.root, store, data.summary()["counts"]["labeled"], force=args.force, truth_id=truth_id,
                             # The Orin's unified RAM cannot fit forked data loaders
                             # beside CUDA training. Keep batch, pixels and quality gates.
                             train=lambda: Path(train_detector(config.root, data.export(), epochs=args.epochs, workers=0)["model"]),
                             evaluate=lambda model: combine([evaluate(config, store, t, f, dish_detector=model) for t, f in periods]),
                             evaluate_stills=lambda model: evaluate_frames(config.root, store, dish_detector=model))
                print(json.dumps(result, indent=1))
                return result
        finally:
            store.close()
    elif args.command == "add-faces":
        import json

        from .identity_fit import add_faces
        from .store import Store
        from .vision import LocalVision
        store = Store(config.root)
        try:
            vision = LocalVision(config.root)

            def face_of(path):
                crop = vision._cv.imread(str(path)) if path.is_file() else None
                return None if crop is None else vision.sighting_face(crop)
            vision._load_faces()
            print(json.dumps(add_faces(store, face_of, lambda path: vision.clip_face(path) if path.is_file() else None), indent=1))
        finally:
            store.close()
    elif args.command == "check":
        import shutil

        from .vision import LocalVision
        print("Data directory:", config.root)
        print("FFmpeg:", shutil.which("ffmpeg") or "not installed")
        print("Local vision:", LocalVision(config.root).status()["message"])
        print("Tailscale CLI:", shutil.which("tailscale") or "not installed")


if __name__ == "__main__":
    main()
