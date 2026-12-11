"""Trace a checked left photo backwards for local proof evaluation."""

from __future__ import annotations

import io
import json
import math
import re
import time
from datetime import datetime
from itertools import chain
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageOps

from wash_dishes.putdown import decoded_photos
from wash_dishes.recordings import retained_segments

FPS = 4
LOOKBACK = 30
PRIVATE_PAIR_SPACING = 1.5


def context_rect(size, dish, actor):
    """Include the observed handler and the dish with room for a short move."""
    w, h = size
    x, y, dw, dh = dish
    a, b, aw, ah = actor or dish
    return (
        math.floor(w * max(0.0, min(x, a) - 0.3 * aw)),
        math.floor(h * max(0.0, min(y, b) - 0.3 * ah)),
        math.ceil(w * min(1.0, max(x + dw, a + aw) + 0.3 * aw)),
        math.ceil(h * min(1.0, max(y + dh, b + ah) + 0.3 * ah)),
    )


def preceding(buffer, anchor):
    """Read real frames backwards. Adjacent recorder files can have different write-clock lag."""
    last = anchor
    later = None
    for segment in reversed(retained_segments(buffer)):
        if segment[0] >= anchor:
            continue
        if segment[1] <= anchor - LOOKBACK:
            break
        name = re.fullmatch(r"(\d+)-(\d+)\.ts", segment[2].name)
        if later and (not name or name[1] != later[1] or int(name[2]) + 1 != int(later[2])):
            return
        seam = later is not None
        frames = decoded_photos(
            segment, fps=FPS, t0=anchor - LOOKBACK, t1=anchor, deadline=time.monotonic() + 15
        )
        if not frames:
            return
        for at, jpeg in reversed(frames):
            if at >= last:
                continue
            if last - at > (1 if seam else 2 / FPS + 0.01):
                return
            yield at, jpeg, segment[2].name, seam
            seam = False
            last = at
        if not name:
            return
        later = name


def trace(replay: Path, oid: int, data: dict, model_dir: Path, output: Path, device: str, *, sources=None,
          anchor_picture=None, require_exclusive=None):
    """Save observed mask proposals for inspection outside the household database."""
    from wash_dishes.vision import box_iou, refuse_on_mac
    refuse_on_mac()
    import cv2
    import numpy as np
    import torch
    from transformers import Sam2VideoModel, Sam2VideoProcessor

    folder = replay / "proofs" / str(oid)
    jpeg = anchor_picture if anchor_picture is not None else (folder / "left.jpg").read_bytes()
    panel, anchor = "left", data["left_at"]
    if data.get("method") == "saved_inventory" and anchor - data["putting_at"] > LOOKBACK:
        from wash_dishes.proof_checks import _crop, _image
        from wash_dishes.proof_review import _same_view

        # For a late settling photo, investigate the earlier localized encounter separately.
        nearby = (folder / "putting.jpg").read_bytes()
        if _same_view(_crop(_image(jpeg), data["box"]), _crop(_image(nearby), data["box"])):
            panel, anchor, jpeg = "putting", data["putting_at"], nearby
    with Image.open(io.BytesIO(jpeg)) as im:
        width, height = im.size
    box = data["box"]
    rect = context_rect((width, height), box, data.get("person_box"))
    if panel == "putting":
        # The nearby person in a later snapshot can be a different visitor. Include the
        # neighboring work surface so their position does not crop out the earlier cook.
        left, top, right, bottom = rect
        dx, dy = (right - left) // 2, (bottom - top) // 2
        rect = (max(0, left - dx), max(0, top - dy), min(width, right + dx), min(height, bottom + dy))
    x, y, w, h = box
    prompt = [
        x * width - rect[0],
        y * height - rect[1],
        (x + w) * width - rect[0],
        (y + h) * height - rect[1],
    ]
    if not model_dir.is_dir():
        raise ValueError("A local SAM 2 video model directory is required")
    if require_exclusive is not None and device != "cpu":
        require_exclusive()
    model = Sam2VideoModel.from_pretrained(model_dir, local_files_only=True).to(device).eval()
    processor = Sam2VideoProcessor.from_pretrained(model_dir, local_files_only=True)
    session = processor.init_video_session(
        inference_device=device, inference_state_device=device, video_storage_device="cpu"
    )
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    rows = []
    stop = "end of continuous sampled footage or lookback limit"
    with torch.inference_mode():
        pictures = chain([(anchor, jpeg, None, False)], preceding(replay / "buffer", anchor))
        for i, (at, frame, segment, seam) in enumerate(pictures):
            with Image.open(io.BytesIO(frame)) as source:
                if source.size != (width, height):
                    stop = "camera resolution changed"
                    break
                image = source.convert("RGB").crop(rect)
            inputs = processor(images=image, return_tensors="pt").to(device)
            if i == 0:
                processor.add_inputs_to_inference_session(
                    session,
                    frame_idx=0,
                    obj_ids=1,
                    input_boxes=[[prompt]],
                    original_size=(image.height, image.width),
                )
            result = model(inference_session=session, frame=inputs.pixel_values[0])
            logits = result.pred_masks[0, 0].float().cpu().numpy()
            score = result.object_score_logits.float().item()
            mask = cv2.resize(logits, image.size) > 0
            yy, xx = np.where(mask)
            if not math.isfinite(score) or score <= 0 or not len(xx):
                stop = "tracker lost the object"
                break
            b = [
                (int(xx.min()) + rect[0]) / width,
                (int(yy.min()) + rect[1]) / height,
                (int(xx.max() - xx.min()) + 1) / width,
                (int(yy.max() - yy.min()) + 1) / height,
            ]
            if i == 0 and box_iou(box, b) < 0.5:
                stop = "starting mask misses the checked object"
                break
            if xx.min() == 0 or yy.min() == 0 or xx.max() == image.width - 1 or yy.max() == image.height - 1:
                stop = "object reaches the crop edge"
                break
            contours, _ = cv2.findContours(mask.astype("uint8"), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            pixels = np.asarray(image).copy()
            cv2.drawContours(pixels, contours, -1, (240, 30, 180), 2)
            name = f"{i:03d}.jpg"
            Image.fromarray(pixels).save(output / name)
            if sources is not None and segment is not None:
                sources[segment, at] = frame
            rows.append(
                {
                    "at": at,
                    "box": b,
                    "mask_pixels": int(mask.sum()),
                    "object_score_logit": score,
                    "source_segment": segment,
                    "crossed_segment": seam,
                    "image": name,
                }
            )
    result = {
        "obligation": oid,
        "anchor_at": anchor,
        "anchor_panel": panel,
        "checked_left_at": data["left_at"],
        "before_at": data.get("before_at"),
        "late_at": data.get("late_at"),
        "anchor_box": box,
        "late_box": data.get("late_box") or box,
        "crop_pixels": rect,
        "status": "motion_proposals",
        "stop": stop,
        "frames": rows,
    }
    (output / "motion.json").write_text(json.dumps(result, indent=2) + "\n")
    if rows:
        samples = [rows[i] for i in np.linspace(0, len(rows) - 1, min(12, len(rows)), dtype=int)]
        sheet = Image.new("RGB", (720, 178 * math.ceil(len(samples) / 4)), "white")
        draw = ImageDraw.Draw(sheet)
        for i, row in enumerate(samples):
            px, py = (i % 4) * 180, (i // 4) * 178
            with Image.open(output / row["image"]) as photo:
                sheet.paste(ImageOps.contain(photo, (178, 152)), (px, py + 22))
            draw.text(
                (px + 2, py + 3),
                datetime.fromtimestamp(row["at"], ZoneInfo("America/Los_Angeles")).strftime("%H:%M:%S.%f")[
                    :-4
                ],
                fill="black",
            )
        sheet.save(output / "motion.jpg")
    return result


def _source_photos(replay, packet, rows):
    segments = {seg[2].name: seg for seg in retained_segments(replay / "buffer")}
    wanted = {}
    for row in rows:
        wanted.setdefault(row["source_segment"], []).append(row["at"])
    photos = {}
    for name, times in wanted.items():
        if name in segments:
            # Repeat the trace's selection before encoding any nearby pictures.
            anchor = packet["anchor_at"]
            actual = decoded_photos(segments[name], fps=FPS, t0=anchor - LOOKBACK, t1=anchor,
                                    sample_times=times, deadline=time.monotonic() + 15)
            photos.update(((name, at), jpeg) for at, jpeg in actual)
    return photos


def score_motion(replay, packet, model_dir, output, device, *, sources=None, temporal=None, require_exclusive=None):
    """Score displaced masks with a lone nearby person as candidates. Preserve the camera proof decision."""
    from tempfile import TemporaryDirectory

    from wash_dishes.inventory import overlap
    from wash_dishes.proof_review import REACH, SPACING, Judge, _same_actor, crop, load_head
    from wash_dishes.putdown import _reach
    from wash_dishes.vision import LocalVision, box_iou

    head = load_head(replay) if temporal is None else {"threshold": .90, "min_frames": 3}
    if not head:
        raise ValueError("The replay has no adopted use head")
    trace_rows = list(reversed(packet["frames"]))
    candidates = []
    for row in trace_rows:
        # An occluder can shrink the visible part of a plate while it stays in place.
        box, rest = row["box"], packet["anchor_box"]
        if box_iou(box, rest) >= 0.25 or overlap(box, rest) >= 0.5:
            continue
        if not candidates or row["at"] - candidates[-1]["at"] >= 0.5:
            candidates.append(row)
    limit = 24
    if len(candidates) > limit:
        candidates = [candidates[round(i * (len(candidates) - 1) / (limit - 1))] for i in range(limit)]
    outcomes, pending, observed = [], [], {}
    if candidates:
        first, last = candidates[0]["at"], candidates[-1]["at"]
        padding = 1.85 if temporal is not None else 0
        observations = [row for row in trace_rows if first-padding <= row["at"] <= last+padding]
        photos = sources if sources is not None else _source_photos(replay, packet, observations)
        selected = {(row["source_segment"], row["at"]) for row in candidates}
        with TemporaryDirectory(dir=output) as work:
            (Path(work) / "models").symlink_to((replay / "models").resolve(strict=True))
            detector = LocalVision(Path(work), device=device)
            previous = None
            actor_run = 0
            # Keep intermediate observations when scoring is subsampled. A
            # missing person between two scored frames breaks their association.
            for row in observations:
                at = row["at"]
                key = row["source_segment"], at
                outcome = None
                if key in selected:
                    outcome = {"at": at, "box": row["box"], "mask_image": row["image"], "source_segment": key[0]}
                    outcomes.append(outcome)
                jpeg = photos.get(key)
                if jpeg is None:
                    if outcome is not None:
                        outcome["status"] = "source_frame_unavailable"
                    previous = None
                    continue
                people = detector.people(jpeg)
                nearby = [p for p in people if _reach(row["box"], p["box"]) <= REACH]
                if len(nearby) != 1 or nearby[0]["score"] < 0.3:
                    if outcome is not None:
                        outcome["status"] = "no_unique_person"
                    previous = None
                    continue
                actor = nearby[0]
                if previous is None or not _same_actor(actor, previous[0], people, previous[1], at - previous[2]):
                    actor_run += 1
                previous = (actor, people, at)
                if temporal is not None:
                    observed[at] = (actor_run, row, actor["box"], jpeg)
                if outcome is not None:
                    outcome.update(person_box=actor["box"], actor_run=actor_run)
                    if temporal is None:
                        pending.append((outcome, crop(jpeg, row["box"], actor["box"])))
        del detector
    judge = Judge(model_dir, head, device=device, dtype="bfloat16", require_exclusive=require_exclusive) if pending else None
    for outcome, image in pending:
        outcome["score_image"] = "use-" + outcome["mask_image"]
        image.save(output / outcome["score_image"])
        score = judge.using(image)
        if not math.isfinite(score):
            raise ValueError("The use model returned a nonfinite score")
        outcome.update(status="scored", use_score=score)
    if temporal is not None:
        for outcome in outcomes:
            if "actor_run" not in outcome:
                continue
            at = outcome["at"]
            times = [min(observed, key=lambda t: abs(t-at-d)) for d in (-1.5, 0, 1.5)]
            if any(abs(t-at-d) > .35 or observed[t][0] != outcome["actor_run"]
                   for t, d in zip(times, (-1.5, 0, 1.5))):
                continue
            if len({observed[t][3] for t in times}) != 3:
                continue
            images, boxes, actors = [], [], []
            for t in times:
                _, row, actor_box, jpeg = observed[t]
                with Image.open(io.BytesIO(jpeg)) as src:
                    image = src.convert("RGB")
                image.thumbnail((864, 486), Image.Resampling.BILINEAR)
                images.append(image)
                boxes.append(row["box"])
                actors.append(actor_box)
            outcome.update(status="scored", use_score=temporal.track_score(images, 1, boxes, actors))
    result = {
        "threshold": head["threshold"],
        "minimum_frames": max(2, head.get("min_frames", 2)),
        "minimum_spacing_seconds": SPACING,
        "candidates": outcomes,
    }
    (output / "use-scores.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def write_private_review(replay, folder, packet, scored, output, *, sources=None):
    """Save a review image and describe which observations support it."""
    from itertools import combinations

    from .evidence_image import region, render

    by_actor = {}
    for row in scored["candidates"]:
        if row["status"] == "scored" and row["use_score"] >= scored["threshold"]:
            by_actor.setdefault(row["actor_run"], []).append(row)
    spaced = 0
    pairs = []
    for rows in by_actor.values():
        prior = float("-inf")
        count = 0
        for row in rows:
            if row["at"] - prior >= scored["minimum_spacing_seconds"]:
                prior = row["at"]
                count += 1
        spaced = max(spaced, count)
        pairs.extend((a, b) for a, b in combinations(rows, 2) if b["at"] - a["at"] >= PRIVATE_PAIR_SPACING)
    pair = max(pairs, key=lambda ab: (min(r["use_score"] for r in ab), ab[-1]["at"]), default=())
    result = {
        "status": "private unverified",
        "tracker_stop": packet["stop"],
        "above_threshold": sum(map(len, by_actor.values())),
        "same_actor_frames_at_required_spacing": spaced,
        "published_minimum_frames": scored["minimum_frames"],
        "published_minimum_spacing_seconds": scored["minimum_spacing_seconds"],
        "selected": [],
    }
    before, late = (folder / f"{stage}.jpg" for stage in ("before", "late"))
    if pair and before.is_file() and late.is_file() and packet["before_at"] is not None and packet["late_at"] is not None:
        photos = sources if sources is not None else _source_photos(replay, packet, pair)
        pictures = [photos.get((row["source_segment"], row["at"])) for row in pair]
        if all(pictures):
            def clock(at):
                return datetime.fromtimestamp(at, ZoneInfo("America/Los_Angeles")).strftime("%-I:%M:%S %p")

            before_photo, late_photo = before.read_bytes(), late.read_bytes()
            bounds = region([packet["anchor_box"], packet["late_box"]], late_photo)
            panels = [{"jpeg": before_photo, "label": "Before", "time": clock(packet["before_at"]),
                       "boxes": [packet["anchor_box"]], "region": bounds, "expected": True}]
            for row, photo in zip(pair, pictures, strict=True):
                panels.append({"jpeg": photo, "label": "Possible use", "time": clock(row["at"]),
                               "boxes": [row["box"]], "person_boxes": [row["person_box"]], "people": True})
            panels.append({"jpeg": late_photo, "label": "Later photo", "time": clock(packet["late_at"]),
                           "boxes": [packet["late_box"]], "region": bounds})
            day = datetime.fromtimestamp(packet["before_at"], ZoneInfo("America/Los_Angeles")).strftime("%A, %b %-d · Pacific")
            (output / "private-review.jpg").write_bytes(render("Unverified dish use", day, panels))
            result["selected"] = list(pair)
            result["pair_spacing_seconds"] = pair[-1]["at"] - pair[0]["at"]
    (output / "private-review.json").write_text(json.dumps(result, indent=2) + "\n")


def pending_motion(store):
    """Find retained, withheld use cases that still have a checked source photo."""
    from .evidence_claims import PROOF_KEEP
    from .proof_review import NOBODY, NOT_USED, UNLINKED
    from .store import stamp, utcnow

    with store.lock:
        rows = store.conn.execute(
            """SELECT obligation_id,data FROM proofs
            WHERE status='vetoed' AND created_at>=? AND json_extract(data,'$.reason') IN (?,?,?)
            ORDER BY obligation_id""",
            (stamp(utcnow() - PROOF_KEEP), UNLINKED, NOT_USED, NOBODY),
        ).fetchall()
    missing = []
    for oid, encoded in rows:
        folder = store.root / "proofs" / str(oid)
        if not folder.is_symlink() and (folder / "left.jpg").is_file() and (
            not (folder / "motion" / "use-scores.json").is_file()
            or not (folder / "continuity" / "review.json").is_file()
        ):
            missing.append((oid, encoded, folder))
    return missing


def _save_private(store, oid, encoded, output, target):
    with store.lock:
        current = store.conn.execute(
            "SELECT 1 FROM proofs WHERE obligation_id=? AND status='vetoed' AND data=?",
            (oid, encoded),
        ).fetchone()
        if current and target.parent.is_dir() and not target.parent.is_symlink():
            output.rename(target)
            return True
    return False


def inspect_withheld(store, model_dir: Path, use_model: Path, device: str | None, *, require_exclusive=None):
    """Build private candidate packets without changing a resident proof verdict."""
    from functools import cache
    from tempfile import TemporaryDirectory

    from .process_lock import process_lock
    from .proof_continuity import write_review

    buffer = store.root / "buffer"

    @cache
    def source_index():
        return retained_segments(buffer)

    receipts = []
    with process_lock(store.root, "proof-motion"):
        for oid, encoded, folder in pending_motion(store):
            data = json.loads(encoded)
            receipt = {"id": oid}
            continuity = folder / "continuity"
            if not (continuity / "review.json").is_file():
                try:
                    with TemporaryDirectory(dir=folder) as work:
                        output = Path(work) / "packet"
                        write_review(buffer, folder, data, output, source_index=source_index)
                        if _save_private(store, oid, encoded, output, continuity):
                            receipt["continuity_packet"] = str(continuity)
                except (OSError, ValueError, RuntimeError) as error:
                    receipt["continuity_error"] = f"Private continuity review could not finish: {error}"
            target = folder / "motion"
            if (target / "use-scores.json").is_file():
                if len(receipt) > 1:
                    receipts.append(receipt)
                continue
            try:
                if device is None:
                    import torch

                    device = "cuda" if torch.cuda.is_available() else "cpu"
                with TemporaryDirectory(dir=folder) as work:
                    output = Path(work) / "packet"
                    # Reuse the actual JPEGs from the bounded track. A second decode can
                    # time out after the tracker already observed all the required pictures.
                    sources = {}
                    packet = trace(store.root, oid, data, model_dir, output, device, sources=sources,
                                   require_exclusive=require_exclusive)
                    scored = score_motion(store.root, packet, use_model, output, device, sources=sources,
                                          require_exclusive=require_exclusive)
                    write_private_review(store.root, folder, packet, scored, output, sources=sources)
                    if _save_private(store, oid, encoded, output, target):
                        receipt.update(motion_packet=str(target), frames=len(packet["frames"]),
                                       scored=sum(c["status"] == "scored" for c in scored["candidates"]))
            except (OSError, ValueError, RuntimeError, ImportError, KeyError, TypeError) as error:
                receipt["error"] = f"Private motion review could not finish: {error}"
            if len(receipt) > 1:
                receipts.append(receipt)
    return receipts
