"""Draw occupied-footage samples, make review sheets, and score verified labels."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import random
import re
from collections import Counter
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path

from PIL import Image, ImageDraw
from recordings import PACIFIC, capture_time, decoded_frames, gaps, indexed_segments, window_segments

LABELS = {"dirty_left", "use", "handoff", "clean", "ambiguous", "cleanup", "camera_gap"}


def read_json(path: Path):
    return json.loads(path.read_text())


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n")


def tsv(path: str):
    with Path(path).open(newline="") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def sample(config: dict) -> dict:
    """Draw one covered occupied interval per date/position stratum using only activity logs."""
    positions: dict[str, str] = {}
    days: dict[str, str] = {}
    picked = []
    for group in config["strata"]:
        position, date, split = (group[key] for key in ("position", "date", "split"))
        if split not in {"development", "holdout"}:
            raise ValueError(f"Unknown split {split!r}")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", position):
            raise ValueError("Use a short camera position identifier")
        if days.setdefault(date, split) != split or positions.setdefault(position, split) != split:
            raise ValueError("A whole date and camera position must stay in one split")
        day_start = datetime.fromisoformat(date).replace(tzinfo=PACIFIC)
        day_end = day_start + timedelta(days=1)
        covered = [(capture_time(row["start"]), capture_time(row["end"])) for row in tsv(group["covered"])]
        duration = int(config["seconds"])
        if duration < 1:
            raise ValueError("Sample duration must be positive")
        rng = random.Random(f"{config['seed']}:{position}:{date}")
        eligible = []
        for row in tsv(group["activity"]):
            start, end = capture_time(row["start"]), capture_time(row["end"])
            for left, right in covered:
                lower, upper = max(start, left, day_start), min(end, right, day_end)
                if (upper - lower).total_seconds() >= duration:
                    eligible.append((lower, upper))
        if not eligible:
            raise ValueError(f"No covered activity of at least {duration}s for {date}, {position}")
        start, end = rng.choice(sorted(set(eligible)))
        start += timedelta(seconds=rng.randint(0, int((end - start).total_seconds()) - duration))
        picked.append({
            **group, "id": f"{date}-{position}", "start": start.isoformat(),
            "end": (start + timedelta(seconds=duration)).isoformat(),
            "eligible_intervals": len(set(eligible)),
        })
    if len({window["id"] for window in picked}) != len(picked):
        raise ValueError("List each date and position once")
    return {"seed": config["seed"], "seconds": config["seconds"], "windows": picked}


def sheets(cohort: dict, output: Path, *, fps: float) -> None:
    """Expose every reviewed sample and uncovered interval so coverage can be audited."""
    if not 1 <= fps <= 10:
        raise ValueError("Dense sheets require 1–10 frames per second")
    output.mkdir(parents=True, exist_ok=False)
    manifest = {}
    for window in cohort["windows"]:
        start, end = (capture_time(window[key]) for key in ("start", "end"))
        segments = indexed_segments(Path(window["index"]), Path(window["footage"]))
        seen = set()

        def pictures():
            for entry in window_segments(segments, start, end):
                if not entry.path.is_file():
                    continue
                for at, jpeg in decoded_frames(entry, fps, width=576):
                    if start <= at < end and at not in seen:
                        seen.add(at)
                        yield at, jpeg, entry.path.name

        receipt = {"gaps": [[str(left), str(right)] for left, right in gaps(segments, start, end)], "sheets": []}
        files = pictures()
        while cells := list(islice(files, 12)):
            page = Image.new("RGB", (576 * 3, 350 * 4))
            labels = ImageDraw.Draw(page)
            frames = []
            for index, (at, jpeg, source) in enumerate(cells):
                x, y = index % 3 * 576, index // 3 * 350
                with Image.open(io.BytesIO(jpeg)) as image:
                    image.thumbnail((576, 326))
                    page.paste(image, (x, y))
                labels.text((x + 8, y + 327), at.astimezone(PACIFIC).isoformat(), fill="white")
                frames.append({"at": at.isoformat(), "segment": source})
            file = f"{window['id']}-{len(receipt['sheets']):03}.jpg"
            page.save(output / file, quality=90)
            receipt["sheets"].append({"file": file, "frames": frames})
        manifest[window["id"]] = receipt
    write_json(output / "sources.json", manifest)


def score(cohort: dict, truth: dict, predictions: dict, review: dict) -> dict:
    """Compare exact-object links audited against footage; nearby detections alone do not match."""
    windows = {window["id"]: window for window in cohort["windows"]}
    if set(truth["coverage"]) != set(windows) or any(not basis.strip() for basis in truth["coverage"].values()):
        raise ValueError("Require a review receipt for every sampled window, including zero-event windows")
    def coverage_stamp(row):
        return (row["id"], row["position"], capture_time(row["start"]), capture_time(row["end"]))

    if {coverage_stamp(row) for row in predictions["windows"]} != {coverage_stamp(row) for row in windows.values()}:
        raise ValueError("Predictions must cover the sampled windows")
    events = {event["id"]: event for event in truth["events"]}
    if len(events) != len(truth["events"]):
        raise ValueError("Truth event ids must be unique")
    for event in events.values():
        window = windows[event["window"]]
        at = capture_time(event["at"])
        if (event["label"] not in LABELS or not event.get("source") or not event.get("review")
                or not capture_time(window["start"]) <= at < capture_time(window["end"])):
            raise ValueError(f"Invalid or undocumented event {event['id']}")
        if event["label"] == "dirty_left":
            if event.get("attribution") not in ("known", "unprovable"):
                raise ValueError("Dirty dishes need an explicit attribution verdict")
            if event.get("origin") not in ("new", "already_out"):
                raise ValueError("Dirty dishes need an observed deposit or already-out label")
        if event.get("attribution") == "known" and not event.get("person"):
            raise ValueError("A known user needs a private person label")

    items = {item["id"]: item for item in predictions["obligations"]}
    links = {}
    used = set()
    for link in review["links"]:
        event, item = events[link["event"]], items[link["obligation"]]
        if event["id"] in links or item["id"] in used or not link.get("exact_object_review"):
            raise ValueError("Each reviewed exact object may be linked once")
        if event["label"] != "dirty_left":
            raise ValueError("Recall links must reference dirty dishes")
        if link.get("name_evidence") not in (None, "exact_use", "move_only", "ambiguous"):
            raise ValueError("Unknown name evidence verdict")
        links[event["id"]] = link
        used.add(item["id"])

    eligible = set(predictions["review_ids"])
    if not eligible <= items.keys():
        raise ValueError("House review eligibility must refer to recorded obligations")
    names = predictions["review_names"]
    if not {int(oid) for oid in names} <= eligible:
        raise ValueError("Displayed names must belong to the review queue")
    categories = {"all": Counter()}
    for window in windows.values():
        for key in ("split", "position", "id"):
            categories.setdefault(window[key], Counter())
    details = []
    for event in events.values():
        window = windows[event["window"]]
        counters = [categories.setdefault(key, Counter()) for key in
                    ("all", window["split"], window["position"], window["id"])]
        for counter in counters:
            counter[event["label"]] += 1
        if event["label"] != "dirty_left":
            continue
        link = links.get(event["id"])
        item = items[link["obligation"]] if link else None
        in_review = item is not None and item["id"] in eligible
        person_id = names.get(str(item["id"])) if in_review else None
        expected = event["attribution"]
        correct = (in_review and person_id is not None and expected == "known"
                   and review.get("resident_labels", {}).get(str(person_id)) == event["person"]
                   and link.get("name_evidence") == "exact_use")
        for counter in counters:
            counter["tracked"] += item is not None
            counter["new_dirty"] += event["origin"] == "new"
            counter["new_dirty_tracked"] += item is not None and event["origin"] == "new"
            counter["new_deposits_observed"] += event["origin"] == "new" and bool(link and link.get("deposit_observed"))
            counter["reached_review"] += in_review
            counter["due_truth"] += event.get("visible_after_deadline") is True
            counter["due_unknown"] += event.get("visible_after_deadline") is None
            counter["due_reached_review"] += in_review and event.get("visible_after_deadline") is True
            counter["reviewed_known_user"] += in_review and expected == "known"
            counter["reviewed_unprovable"] += in_review and expected == "unprovable"
            counter["named"] += person_id is not None
            counter["defensible_name"] += correct
            counter["unprovable_abstention"] += in_review and expected == "unprovable" and person_id is None
            counter["known_user_abstention"] += in_review and expected == "known" and person_id is None
        details.append({"event": event["id"], "obligation": item["id"] if item else None,
                        "reached_review": in_review, "defensible_name": correct,
                        "camera_name": person_id is not None})

    def rate(counts: Counter, numerator: str, denominator: str):
        return counts[numerator] / counts[denominator] if counts[denominator] else None

    out = {
        "groups": {group: {"counts": dict(counts),
                           "tracking_recall": rate(counts, "tracked", "dirty_left"),
                           "new_dirty_object_recall": rate(counts, "new_dirty_tracked", "new_dirty"),
                           "observed_deposit_recall": rate(counts, "new_deposits_observed", "new_dirty"),
                           "review_recall": rate(counts, "due_reached_review", "due_truth"),
                           "defensible_name_rate": rate(counts, "defensible_name", "named"),
                           "unprovable_abstention_rate": rate(counts, "unprovable_abstention", "reviewed_unprovable")}
                   for group, counts in categories.items()},
        "unlinked_review_ids": sorted(eligible - used),
        "details": details,
    }
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    draw = commands.add_parser("sample")
    draw.add_argument("config", type=Path)
    draw.add_argument("out", type=Path)
    make = commands.add_parser("sheets")
    make.add_argument("cohort", type=Path)
    make.add_argument("out", type=Path)
    make.add_argument("--fps", type=float, default=1)
    grade = commands.add_parser("score")
    for name in ("cohort", "truth", "predictions", "review", "out"):
        grade.add_argument(name, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "sample":
        write_json(args.out, sample(read_json(args.config)))
    elif args.command == "sheets":
        sheets(read_json(args.cohort), args.out, fps=args.fps)
    else:
        inputs = (args.cohort, args.truth, args.predictions, args.review)
        result = score(*(read_json(path) for path in inputs))
        result["input_sha256"] = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in inputs}
        write_json(args.out, result)


if __name__ == "__main__":
    main()
