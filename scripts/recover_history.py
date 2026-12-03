"""Replay a bounded detection journal into a private, local operator review queue."""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wash_dishes.config import monitoring_areas  # noqa: E402
from wash_dishes.inventory import area_for, in_area, overlap  # noqa: E402
from wash_dishes.vision import box_iou, same_dish_family  # noqa: E402

PACIFIC = ZoneInfo("America/Los_Angeles")
CONTEXT = 120
MAX_SIGHTING_GAP = 180
POST_DEADLINE = 120
SEGMENT_GAP = 15
SEGMENT_NAME = re.compile(r"\d+-\d+\.ts")


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, PACIFIC).isoformat(timespec="milliseconds")


def parse_at(value: str) -> float:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"Timestamp needs a UTC offset: {value}")
    return parsed.timestamp()


@dataclass
class Track:
    area: dict
    anchor: list[float]
    family: str
    hits: list[tuple[float, str, list[float]]] = field(default_factory=list)
    people: float | None = None
    prior_frames: int = 0
    ambiguous_at: float | None = None

    @property
    def first(self) -> float:
        return self.hits[0][0]

    @property
    def last(self) -> float:
        return self.hits[-1][0]


def candidate(track: Track, start: float, end: float, deadline: int) -> dict | None:
    due = track.first + deadline
    if not start <= track.first < end or due > end or track.people is None or track.prior_frames < 3:
        return None
    early = [h for h in track.hits if h[0] <= track.first + 90]
    late = [h for h in track.hits if due <= h[0] <= due + POST_DEADLINE]
    if len(early) < 3 or len(late) < 3:
        return None
    # Recompute from only the sightings relevant to the claim. Later detector jitter
    # must not change the id, kind or continuity for this evidence.
    kind = Counter(h[1] for h in early).most_common(1)[0][0]
    area = track.area["id"]
    signature = json.dumps([area, track.first, track.anchor], separators=(",", ":"))
    case_id = "recovery-" + hashlib.sha256(signature.encode()).hexdigest()[:12]
    timestamps = [h[0] for h in track.hits if h[0] <= late[0][0]]
    return {
        "id": case_id, "kind": kind, "area": area, "location": track.area["name"],
        "box": track.anchor, "first_detection": stamp(track.first),
        "before_probe": stamp(track.people - 10), "local_activity": stamp(track.people),
        "settled_probe": stamp(early[len(early) // 2][0]),
        "deadline_from_first_detection": stamp(due), "after_deadline_probe": stamp(late[0][0]),
        "sightings_before_late_probe": len(timestamps),
        "max_sighting_interval_seconds": round(max(b - a for a, b in zip(timestamps, timestamps[1:])), 3),
        "ambiguous_match_before_late_probe": track.ambiguous_at is not None and track.ambiguous_at <= late[0][0],
    }


def replay(journal: Path, areas: list[dict], start: float, end: float, deadline: int) -> tuple[list[dict], dict]:
    with journal.open() as stream:
        return replay_frames(stream, areas, start, end, deadline)


def replay_frames(stream, areas: list[dict], start: float, end: float, deadline: int) -> tuple[list[dict], dict]:
    active: list[Track] = []
    cases = []
    activity: dict[str, float] = {}
    frame_times: list[float] = []
    previous = None
    for line in stream:
        at, detections = json.loads(line)
        if at > end:
            break
        if previous is not None and at <= previous:
            raise ValueError("Journal frame timestamps must be strictly increasing.")
        if previous is not None and at - previous > MAX_SIGHTING_GAP:
            cases.extend(found for t in active if (found := candidate(t, start, end, deadline)))
            active.clear()
            activity.clear()
        previous = at
        prior_frames = len(frame_times) - bisect.bisect_left(frame_times, at - CONTEXT)
        frame_times.append(at)
        for t in active:
            if at - t.last > MAX_SIGHTING_GAP and (found := candidate(t, start, end, deadline)):
                cases.append(found)
        active = [t for t in active if at - t.last <= MAX_SIGHTING_GAP]

        people = [d["box"] for d in detections if d["kind"] == "person" and d["score"] >= .35]
        dishes = []
        for p in people:
            for area in areas:
                if in_area(p, area["box"]):
                    activity[area["id"]] = at
        for detection in detections:
            if detection["kind"] == "person" or detection["score"] < .25:
                continue
            box = detection["box"]
            area = area_for(box, areas)
            if area and area["role"] in ("dirty", "sink"):
                dishes.append((detection, area))

        choices = {}
        contenders = Counter()
        for index, (d, area) in enumerate(dishes):
            matches = [(box_iou(t.anchor, d["box"]), i) for i, t in enumerate(active)
                       if t.area["id"] == area["id"] and same_dish_family(t.family, d["kind"])]
            choices[index] = sorted(((score, i) for score, i in matches if score >= .45), reverse=True)
            contenders.update(i for _, i in choices[index])
        for index, (d, area) in enumerate(dishes):
            hit = (at, d["kind"], d["box"])
            if matches := choices[index]:
                _, number = matches[0]
                if len(matches) > 1 or contenders[number] > 1:
                    for _, i in matches:
                        if active[i].ambiguous_at is None:
                            active[i].ambiguous_at = at
                    continue
                active[number].hits.append(hit)
            elif d["score"] >= .35:
                nearby = activity.get(area["id"], 0)
                active.append(Track(area, d["box"], d["kind"], [hit],
                                    nearby if at - nearby <= CONTEXT else None, prior_frames))
    cases.extend(found for t in active if (found := candidate(t, start, end, deadline)))
    bounds = [start, *(t for t in frame_times if start < t < end), end]
    intervals = sorted(((b - a, a, b) for a, b in zip(bounds, bounds[1:])), reverse=True)
    return sorted(cases, key=lambda c: (c["first_detection"], c["id"])), {
        "frames": sum(start <= t <= end for t in frame_times),
        "context_frames": sum(t < start for t in frame_times),
        "max_interval_seconds": round(intervals[0][0], 3),
        "intervals_over_10_seconds": sum(gap > 10 for gap, _, _ in intervals),
        "intervals_over_60_seconds": [[stamp(lo), stamp(hi)] for gap, lo, hi in intervals if gap > 60],
    }


def possible_duplicates(case: dict, existing: list[dict]) -> list[int]:
    first = parse_at(case["first_detection"])
    late = parse_at(case["after_deadline_probe"])
    ids = []
    for item in existing:
        entered = parse_at(item["created_at"])
        if item["resolved_at"]:
            last = parse_at(item["resolved_at"])
        elif item["lifecycle"] in ("open", "disputed"):
            last = float("inf")
        else:
            last = parse_at(item["last_seen_at"] or item["created_at"])
        if entered > late + CONTEXT or last < first - CONTEXT:
            continue
        box = json.loads(item["box"] or "null")
        kinds = [d["kind"] for d in json.loads(item["dishes"])]
        same_kind = any(same_dish_family(k, case["kind"]) for k in kinds)
        if (box and (box_iou(box, case["box"]) >= .25 or
                     (same_kind and overlap(box, case["box"]) >= .55))
                or not box and same_kind and item["location"] == case["location"]):
            ids.append(item["id"])
    return sorted(ids)


def week_for(at: float, end: float, weeks: list[dict]) -> dict:
    day = datetime.fromtimestamp(at, PACIFIC).date()
    monday = day - timedelta(days=day.weekday())
    closes = datetime.combine(monday + timedelta(days=7), datetime.min.time(), PACIFIC) + timedelta(hours=12)
    frozen = next((w for w in weeks if w["start"] == monday.isoformat()), None)
    return {"start": monday.isoformat(), "closes_at": stamp(closes.timestamp()),
            "closed": frozen is not None or closes.timestamp() <= end}


@dataclass(frozen=True)
class Segment:
    modified_ns: int
    name: str
    size: int

    @property
    def end(self) -> float:
        return self.modified_ns / 1e9


class Recordings:
    def __init__(self, manifest: Path, folders: list[Path], clock_lag: float):
        self.folders = folders
        self.clock_lag = clock_lag
        segments = []
        for line in manifest.read_text().splitlines():
            name, modified, size = line.split("\t")
            if not SEGMENT_NAME.fullmatch(name) or int(size) <= 0:
                raise ValueError(f"Invalid recording entry: {line}")
            segments.append(Segment(int(modified), name, int(size)))
        self.segments = sorted(segments, key=lambda s: (s.modified_ns, s.name))
        if not self.segments or len({s.name for s in self.segments}) != len(self.segments):
            raise ValueError("Recording manifest must list distinct, nonempty segments.")
        self.ends = [s.end - clock_lag for s in self.segments]
        self.by_name = {s.name: s for s in self.segments}

    def file(self, s: Segment) -> Path | None:
        for folder in self.folders:
            path = folder / s.name
            if path.is_file() and path.stat().st_size == s.size:
                return path
        return None

    def at(self, lo: float, hi: float) -> list[Segment]:
        first = bisect.bisect_left(self.ends, lo)
        last = bisect.bisect_left(self.ends, hi)
        return self.segments[first:min(last + 1, len(self.ends))]

    def problems(self, lo: float, hi: float) -> dict:
        selected = self.at(lo, hi)
        left = bisect.bisect_left(self.ends, lo)
        times = [*self.ends[max(0, left - 1):left], *(s.end - self.clock_lag for s in selected)]
        write_intervals = [b - a for a, b in zip(times, times[1:])]
        return {
            "expected_segments": len(selected),
            "max_write_interval_seconds": round(max(write_intervals, default=0), 3),
            "edge_uncovered": lo < self.ends[0] or hi > self.ends[-1],
            "write_gaps": [[stamp(a), stamp(b)] for a, b in zip(times, times[1:]) if b - a > SEGMENT_GAP],
            "missing_local_segments": sum(self.file(s) is None for s in selected),
        }

    def probe(self, at: float) -> list[str]:
        # Mtime is a lookup hint. Inspect the camera overlay for the actual time.
        return [s.name for s in self.at(at - 3, at + 3)]


def decorate(case: dict, history: dict, recordings: Recordings, end: float) -> dict:
    due = parse_at(case["deadline_from_first_detection"])
    lo = parse_at(case["before_probe"])
    hi = parse_at(case["after_deadline_probe"]) + 30
    existing = possible_duplicates(case, history["items"])
    return case | {
        "possible_production_duplicates": existing,
        "week": week_for(due, end, history["weeks"]),
        "footage": recordings.problems(lo, hi),
        "probes": {key: recordings.probe(parse_at(case[key])) for key in
                   ("before_probe", "local_activity", "settled_probe", "after_deadline_probe")},
    }


def write_queue(path: Path, payload: dict) -> None:
    # Opening this connection never opens the production database. Stable keys and a
    # transaction make repeat runs converge and preserve the last complete queue on error.
    if path.is_symlink() or path.exists() and not path.is_file():
        raise ValueError("Queue must be a regular file.")
    with closing(sqlite3.connect(path)) as connection, connection:
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {"recovery_meta", "recovery_cases"}:
            raise ValueError("Output database already contains unrelated tables.")
        connection.execute("CREATE TABLE IF NOT EXISTS recovery_meta (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)")
        connection.execute("CREATE TABLE IF NOT EXISTS recovery_cases (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        meta = {key: value for key, value in payload.items() if key != "cases"}
        connection.execute("INSERT OR REPLACE INTO recovery_meta VALUES (1,?)", (json.dumps(meta, sort_keys=True),))
        connection.execute("DELETE FROM recovery_cases")
        connection.executemany("INSERT INTO recovery_cases VALUES (?,?)",
                               ((c["id"], json.dumps(c, sort_keys=True)) for c in payload["cases"]))


def replay_queue(journal: Path, history: dict, recordings: Recordings, start: float, end: float) -> dict:
    deadline = history["settings"]["deadline_minutes"]
    if not isinstance(deadline, int) or not 1 <= deadline <= 1440 or end <= start:
        raise ValueError("Need an increasing window and a positive production deadline in minutes.")
    areas = monitoring_areas(history["settings"])
    cases, journal_coverage = replay(journal, areas, start, end, deadline * 60)
    return {
        "window": {"start": stamp(start), "end": stamp(end)}, "deadline_minutes": deadline,
        "journal": journal_coverage,
        "recordings": recordings.problems(start, end),
        "recording_clock_lag_seconds": recordings.clock_lag,
        "production_records_checked": len(history["items"]),
        "closed_week_snapshot_hashes": history["weeks"],
        "cases": [decorate(case, history, recordings, end) for case in cases],
    }


def publish(path: Path, content: str) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    temporary.replace(path)


PANELS = ("before", "placed", "still_here")
USE_PANELS = ("use_one", "use_two")
EVIDENCE_ORDER = ("before", *USE_PANELS, "placed", "still_here")
STATUSES = {"unreviewed", "excluded", "unresolved", "recovered"}


def apply_reviews(payload: dict, reviews: dict, recordings: Recordings, out: Path) -> None:
    unknown = set(reviews) - {c["id"] for c in payload["cases"]}
    if unknown:
        raise ValueError(f"Review refers to unknown candidates: {', '.join(sorted(unknown))}")
    final = []
    for case in payload["cases"]:
        review = reviews.get(case["id"], {})
        status = review.get("status", "unreviewed")
        if status not in STATUSES or status != "unreviewed" and not review.get("notes"):
            raise ValueError(f"{case['id']} needs a valid status and an observation.")
        evidence = review.get("evidence", {})
        if set(evidence) - set(EVIDENCE_ORDER):
            raise ValueError(f"{case['id']} has an unknown evidence panel.")
        witnesses = {}
        for panel, witness in evidence.items():
            source = recordings.by_name.get(witness["segment"])
            at = parse_at(witness["at"])
            offset = witness["offset"]
            # The operator reads the actual camera clock. The manifest provides
            # an independent coarse check, including for unexpectedly long segments.
            if source is None or not 0 <= offset <= SEGMENT_GAP or not -SEGMENT_GAP <= at - source.end <= 5:
                raise ValueError(f"{case['id']} {panel} does not match the source segment timestamp.")
            if (path := recordings.file(source)) is None:
                raise ValueError(f"{case['id']} {panel} source is missing or incomplete: {source.name}")
            witnesses[panel] = (path, stamp(at), offset)
        if status == "recovered":
            if set(EVIDENCE_ORDER) != set(witnesses) or case["possible_production_duplicates"] or not review.get("continuity"):
                raise ValueError(f"{case['id']} needs all panels, continuity and a clear duplicate check.")
            before, placed, late = (parse_at(witnesses[p][1]) for p in PANELS)
            use_one, use_two = (parse_at(witnesses[p][1]) for p in USE_PANELS)
            if not before <= use_one < use_two <= placed:
                raise ValueError(f"{case['id']} needs two ordered use frames before placement.")
            first = parse_at(case["first_detection"])
            due = placed + payload["deadline_minutes"] * 60
            end = parse_at(payload["window"]["end"])
            if not before < placed <= first + 90 or placed < first - CONTEXT or not due <= late <= end:
                raise ValueError(f"{case['id']} visual timestamps do not establish an in-window deadline.")
            if placed < parse_at(payload["window"]["start"]):
                raise ValueError(f"{case['id']} placement predates the recovery window.")
            coverage = recordings.problems(before, late)
            if coverage["edge_uncovered"] or coverage["write_gaps"] or coverage["missing_local_segments"]:
                raise ValueError(f"{case['id']} has an unaccounted-for recording gap during visual review.")
            case["verified_deadline"] = stamp(due)
            case["verified_recording_coverage"] = coverage
            case["week"] = week_for(due, end, payload["closed_week_snapshot_hashes"])
            case["review_queue"] = "closed_week_archive" if case["week"]["closed"] else "operator_review"
            final.append(case)
        case.update(status=status, notes=review.get("notes"), continuity=review.get("continuity"))
        case["evidence"] = {p: extract_panel(out, case["id"], p, *w) for p, w in witnesses.items()}
    for index, case in enumerate(final):
        for other in final[:index]:
            simultaneous = (parse_at(case["evidence"]["placed"]["at"]) <= parse_at(other["evidence"]["still_here"]["at"])
                            and parse_at(other["evidence"]["placed"]["at"]) <= parse_at(case["evidence"]["still_here"]["at"]))
            if simultaneous and overlap(case["box"], other["box"]) >= .55:
                raise ValueError(f"{case['id']} and {other['id']} may be the same physical dish.")


def extract_panel(out: Path, case_id: str, panel: str, source: Path, at: str, offset: float) -> dict:
    folder = out / "evidence"
    folder.mkdir(exist_ok=True, mode=0o700)
    name = f"{case_id}-{panel}.jpg"
    process = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-threads", "2", "-i", str(source), "-ss", str(offset),
         "-frames:v", "1", "-pix_fmt", "yuvj420p", "-q:v", "2", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
        capture_output=True, check=True, timeout=20)
    if not process.stdout.startswith(b"\xff\xd8") or not process.stdout.endswith(b"\xff\xd9"):
        raise ValueError(f"{case_id} {panel} did not decode as a complete JPEG.")
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(process.stdout)
    temporary.replace(folder / name)
    return {"at": at, "segment": source.name, "offset": offset, "image": f"evidence/{name}"}


def display_time(value: str) -> str:
    at = datetime.fromisoformat(value).astimezone(PACIFIC)
    return f"{at:%a %b} {at.day}, {at.hour % 12 or 12}:{at:%M:%S %p} PT"


def render(payload: dict) -> str:
    counts = Counter(c.get("review_queue", c["status"]) for c in payload["cases"])
    out = [
        "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width, initial-scale=1'>",
        "<title>Dish Watch recovery</title>",
        "<style>body{max-width:72rem;margin:2rem auto;padding:0 1rem;font:1rem/1.5 system-ui;color:#20252a;background:#faf9f6}"
        "article{background:white;padding:1rem;margin:1rem 0;border:1px solid #dfded9;border-radius:.5rem}"
        "figure{margin:0;flex:1 1 15rem}img{display:block;width:100%;height:auto}"
        ".panels{display:flex;flex-wrap:wrap;gap:1rem}small{overflow-wrap:anywhere}summary{cursor:pointer}</style>",
        "<h1>Dish Watch recovery</h1>",
        f"<p>{display_time(payload['window']['start'])} through {display_time(payload['window']['end'])}.</p>",
        f"<p>{counts['operator_review']} current-week cases, {counts['closed_week_archive']} closed-week observations, "
        f"{counts['excluded']} excluded, {counts['unresolved']} unresolved and {counts['unreviewed']} awaiting review.</p>",
        f"<p>{payload['journal']['frames']:,} journal frames. "
        f"{payload['recordings']['missing_local_segments']:,} of {payload['recordings']['expected_segments']:,} manifest segments were absent or incomplete locally. "
        f"The largest segment write interval was {payload['recordings']['max_write_interval_seconds']} seconds. "
        f"The largest journal interval was {payload['journal']['max_interval_seconds']} seconds. "
        "Segment write times estimate coverage. Reviewed photographs carry the visible camera time.</p>",
        "<p>Recovered cases document a visible deposit and the same dish still out beyond its deadline. "
        "Ownership and scoring require their own evidence and decision.</p>",
    ]
    order = ("operator_review", "closed_week_archive", "unresolved", "excluded", "unreviewed")
    labels = {"operator_review": "Current-week operator review", "closed_week_archive": "Closed-week observations",
              "unresolved": "Unresolved candidates", "excluded": "Excluded candidates", "unreviewed": "Awaiting review"}
    for group in order:
        out.append(f"<h2>{labels[group]} ({counts[group]})</h2>")
        for c in payload["cases"]:
            if c.get("review_queue", c["status"]) != group:
                continue
            heading = escape(f"{c['kind'].capitalize()} · {c['location']}")
            deadline = c.get("verified_deadline", c["deadline_from_first_detection"])
            out.extend([f"<article id='{c['id']}'><h3>{heading}</h3>",
                        f"<p>First detection {display_time(c['first_detection'])}. Deadline {display_time(deadline)}. "
                        f"Week of {c['week']['start']}.</p>"])
            if c["notes"]:
                out.append(f"<p>{escape(c['notes'])}</p>")
            if c["continuity"]:
                out.append(f"<p>{escape(c['continuity'])}</p>")
            if c["possible_production_duplicates"]:
                out.append(f"<p>Possible production records {', '.join(map(str, c['possible_production_duplicates']))}.</p>")
            if c["evidence"]:
                out.append("<div class=panels>")
                for panel in EVIDENCE_ORDER:
                    if e := c["evidence"].get(panel):
                        label = panel.replace("_", " ").capitalize()
                        out.append(f"<figure><a href='{e['image']}'><img loading=lazy src='{e['image']}' alt='{label}'></a>"
                                   f"<figcaption>{label} · {display_time(e['at'])}<br><small>{e['segment']} at {e['offset']} s</small></figcaption></figure>")
                out.append("</div>")
            out.append("<details><summary>Journal and video references</summary>")
            out.append(f"<p>{c['sightings_before_late_probe']} supporting journal detections. "
                       f"Largest interval between matching detections {c['max_sighting_interval_seconds']} seconds.</p>")
            probe_segments = sorted({s for segments in c["probes"].values() for s in segments})
            out.append(f"<small>{c['id']} · {', '.join(probe_segments)}</small></details></article>")
    return "\n".join(out) + "</html>\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", type=Path, required=True, help="Local NDJSON with [epoch seconds, detections].")
    parser.add_argument("--history", type=Path, required=True, help="Local settings, obligation metadata and closed-week hashes.")
    parser.add_argument("--manifest", type=Path, required=True, help="Local TSV with segment basename, mtime in ns, byte size.")
    parser.add_argument("--recordings", type=Path, action="append", required=True, help="Local recording directory. Repeat to include additional copies.")
    parser.add_argument("--clock-lag", type=float, required=True, help="Measured recorder write-clock lag for looking up video.")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--review", type=Path, help="Local visual review decisions keyed by replay candidate id.")
    parser.add_argument("--out", type=Path, required=True, help="Dedicated local output directory.")
    args = parser.parse_args()
    if any(not path.is_dir() for path in args.recordings):
        parser.error("Each recordings argument needs an existing local directory.")
    if not -10 <= args.clock_lag <= 10:
        parser.error("Clock lag must be between -10 and 10 seconds.")
    os.umask(0o077)
    args.out.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.out.is_symlink() or args.out.stat().st_mode & 0o077:
        parser.error("Output directory must be private (0700).")
    history = json.loads(args.history.read_text())
    recordings = Recordings(args.manifest, args.recordings, args.clock_lag)
    payload = replay_queue(args.journal, history, recordings, parse_at(args.start), parse_at(args.end))
    reviews = json.loads(args.review.read_text()) if args.review else {}
    apply_reviews(payload, reviews, recordings, args.out)
    write_queue(args.out / "recovery.sqlite", payload)
    publish(args.out / "queue.json", json.dumps(payload, indent=2, sort_keys=True) + "\n")
    publish(args.out / "queue.html", render(payload))
    print(f"{len(payload['cases'])} candidates. Queue: {args.out / 'queue.html'}")


if __name__ == "__main__":
    main()
