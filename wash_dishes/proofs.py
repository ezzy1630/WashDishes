"""Ready-to-send proof pictures for dishes still out after their deadline, made without anyone asking.

A dish qualifies once the camera has photographed it still there after its deadline. The proof worker
then finds the moment it was put down in the rolling recording (putdown.py) and keeps four pictures:
the empty spot, the person putting it down, the dish left there, and the late photo. A proof is shown
only while the dish is still out: once it is cleared, resolved or no longer seen, someone dealt with it
and there is nothing left to send.

With `review` on, a finished proof is saved as 'review' rather than 'ready' and stays off the page
(its dish shows as a plain still-out card) until the hourly footage check (proof_review.py) finds
someone using the dish and passes it to 'ready' with two pictures of that use, or marks it 'vetoed'.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from datetime import timezone as utc
from pathlib import Path
from typing import Protocol

from . import evidence_claims
from .collage import VERSION, dish_name, render, render_out
from .process_lock import process_lock
from .putdown import (
    INSUFFICIENT_PRESENT,
    JOURNAL_ARRIVAL_GAP,
    PRESENT_MINUTES,
    RECORDING_REWIND_GAP,
    REPLAYABLE_VIEWS,
    UNSTABLE_ARRIVAL,
)
from .store import Store, parse_stamp, stamp, utcnow

LATE_LABEL = "Matching dish still visible after the deadline%"
STILL_OUT = timedelta(minutes=30)    # unseen this long means it was taken away
KEEP = evidence_claims.PROOF_KEEP
RETRY = timedelta(minutes=5)
# ProofChecker.__call__ exposes exact rejection reasons. Keep this one contract
# fail-closed: other reasons (including handling/uncovering) never authorize rewind.
ALREADY_THERE = "dish already there in the before picture"
# A shared deadline bounds all decoding/checks. The number of later rejected
# episodes must not stop recovery while time remains; every retry still has to
# be strictly earlier and every returned picture passes the same checks.
TRACE_SECONDS = 1200
ALTERNATE_SECONDS = 45
ALTERNATE_WINDOW = 30 * 60
ALTERNATE_LOOKBACK = 3 * 3600
RECHECK_LEGACY = (JOURNAL_ARRIVAL_GAP, RECORDING_REWIND_GAP, INSUFFICIENT_PRESENT)
RECHECK_REPLAY = (JOURNAL_ARRIVAL_GAP, *REPLAYABLE_VIEWS)
RECOVERABLE_ARRIVAL = frozenset((
    ALREADY_THERE,
    JOURNAL_ARRIVAL_GAP,
    "the put-down search reached its time budget",
    *REPLAYABLE_VIEWS,
    "the spot is hidden in the before picture",
    "a person covers the dish spot in the proposed before or left frame",
    "the dish did not settle into a clear view near the journal arrival",
    "the footage has no clear view after the handling finished",
    "no clear view of the spot just before the dish appeared",
))


class Finder(Protocol):
    def __call__(self, box: list[float], logged: float, until: float, *,
                 earlier_than: float | None = None, deadline: float | None = None) -> dict | str: ...


class Proofs:
    def __init__(self, root: Path, store: Store, media, check: Callable | None = None, *, review: bool = False):
        self.dir = Path(root) / "proofs"
        self.store, self.media = store, media
        self.lock = process_lock(Path(root), "proofs")
        self.check = check
        self.finished = "review" if review else "ready"
        with store.lock, store.conn:
            # Waiting retains its trace while a newer late photo is requested. Terminal failures
            # stay recorded so a bad sequence is not traced repeatedly.
            store.conn.execute("""CREATE TABLE IF NOT EXISTS proofs(obligation_id INTEGER PRIMARY KEY REFERENCES obligations(id),
                status TEXT NOT NULL, created_at TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}')""")
            store.conn.execute("""CREATE TABLE IF NOT EXISTS proof_rejections(obligation_id INTEGER PRIMARY KEY,
                reason TEXT NOT NULL, created_at TEXT NOT NULL, location TEXT, box TEXT NOT NULL, embedding TEXT NOT NULL)""")

    # Dishes still out after their deadline with a late photo and no proof attempt yet. Dishes the camera
    # only found already sitting there (timing_known=0, e.g. after a restart) are included: finding their
    # put-down in the footage is exactly what this is for.
    WAITING = """FROM obligations o JOIN evidence e ON e.obligation_id=o.id AND e.kind='snapshot' AND e.expired=0 AND e.label LIKE ? AND e.created_at>=o.due_at
        WHERE o.archived_at IS NULL AND o.lifecycle='open' AND o.box IS NOT NULL AND o.due_at<=?
          AND o.created_at>=? AND coalesce(o.last_seen_at,o.created_at)>=?
          AND NOT EXISTS (SELECT 1 FROM proofs p WHERE p.obligation_id=o.id
              AND NOT (p.status='untraced' AND ? AND (
                  (json_extract(p.data,'$.gap_search_checked') IS NULL AND coalesce(json_extract(p.data,'$.reason'),'') IN (?,?,?))
                  OR (json_extract(p.data,'$.journal_replay_checked') IS NULL AND json_extract(p.data,'$.reason') IN (?,?,?))
                  OR (json_extract(p.data,'$.reason')=? AND json_extract(p.data,'$.adjacent_file_checked') IS NULL)
                  OR (json_extract(p.data,'$.stored_checked') IS NULL AND coalesce(json_extract(p.data,'$.reason'),'') IN (?,?,?,?)
                      AND EXISTS (SELECT 1 FROM evidence original WHERE original.obligation_id=o.id AND original.expired=0
                                  AND original.kind='snapshot' AND original.label='Before it was put down')))) AND
              (p.status NOT IN ('waiting','searching') OR (p.status='waiting' AND
               (json_extract(p.data,'$.retry_at')>? OR json_extract(p.data,'$.late_at')>=unixepoch(e.created_at)
                OR unixepoch(e.created_at)<coalesce(json_extract(p.data,'$.required_late_at'),0)))))"""

    def _waiting_args(self, now: datetime) -> tuple:
        footage = timedelta(hours=self.store.settings()["buffer_hours"])
        return (LATE_LABEL, stamp(now), stamp(now - footage), stamp(now - STILL_OUT), self.finished == 'review',
                *RECHECK_LEGACY, *RECHECK_REPLAY, RECORDING_REWIND_GAP, *RECHECK_LEGACY, UNSTABLE_ARRIVAL, stamp(now))

    def candidate(self, now: datetime | None = None) -> dict | None:
        now = now or utcnow()
        with self.store.lock:
            row = self.store.conn.execute(f"""SELECT o.id, o.created_at, o.box, e.id late_id, e.filename late_file, e.created_at late_at, e.capture late_capture
                {self.WAITING} ORDER BY EXISTS(SELECT 1 FROM proofs p WHERE p.obligation_id=o.id AND p.status='searching'),
                o.created_at, o.id, e.created_at DESC, e.id DESC LIMIT 1""", self._waiting_args(now)).fetchone()
        return dict(row) if row else None

    def progress(self, now: datetime | None = None) -> dict:
        """What is in the pipeline, so an empty page can say whether anything is coming."""
        now = now or utcnow()
        with self.store.lock:
            checking = self.store.conn.execute(f"SELECT count(DISTINCT o.id) {self.WAITING}", self._waiting_args(now)).fetchone()[0]
            upcoming = self.store.conn.execute("""SELECT count(*) FROM obligations WHERE archived_at IS NULL AND lifecycle='open' AND box IS NOT NULL
                AND due_at>? AND coalesce(last_seen_at,created_at)>=?""", (stamp(now), stamp(now - STILL_OUT))).fetchone()[0]
        return {"checking": checking, "upcoming": upcoming}

    def refresh_waiting(self, jpeg: bytes, inventory: list[dict], at: datetime) -> int:
        """Call after live inventory.process. Only a match from THIS observation can be a late photo.

        Ordinary deadline capture happens once. A waiting proof needs another matched observation,
        not an arbitrary camera snapshot or a cached inventory entry. One new photo per retry is enough.
        """
        observed = stamp(at)
        with self.store.lock:
            due = {r["obligation_id"] for r in self.store.conn.execute("""SELECT p.obligation_id FROM proofs p
                JOIN obligations o ON o.id=p.obligation_id
                WHERE p.status='waiting' AND json_extract(p.data,'$.retry_at')<=?
                  AND o.lifecycle='open' AND o.archived_at IS NULL AND o.last_seen_at=? AND o.due_at<=?
                  AND NOT EXISTS(SELECT 1 FROM evidence e WHERE e.obligation_id=o.id AND e.expired=0
                    AND e.kind='snapshot' AND e.label LIKE ? AND unixepoch(e.created_at)>json_extract(p.data,'$.late_at')
                    AND unixepoch(e.created_at)>=coalesce(json_extract(p.data,'$.required_late_at'),0))""",
                (observed, observed, observed, LATE_LABEL))}
        captured = 0
        for item in inventory:
            oid = item.get("obligation_id")
            if (oid not in due or item.get("last_seen_at") != observed or item.get("ignored")
                    or item.get("unseen_since") or item.get("sink_tracked")
                    or item.get("role") not in ("dirty", "sink") or not item.get("box")):
                continue
            self.media.save_snapshot(oid, jpeg, "Matching dish still visible after the deadline; proof retry", at=at,
                                     capture={"stage": "later", "box": item["box"], "box_kind": "candidate_item"})
            due.remove(oid)
            captured += 1
        return captured

    def _save(self, obligation_id: int, status: str, data: dict) -> None:
        if status == "untraced" and self.finished == "review" and data.get("reason") in (*RECHECK_LEGACY, UNSTABLE_ARRIVAL):
            data = data | {"stored_checked": True}
        if status == "untraced" and data.get("reason") in RECHECK_LEGACY:
            data = data | {"gap_search_checked": True}
        if status == "untraced" and data.get("reason") in RECHECK_REPLAY:
            data = data | {"journal_replay_checked": True}
        if status == "untraced" and data.get("reason") == RECORDING_REWIND_GAP:
            data = data | {"adjacent_file_checked": True}
        with self.store.lock, self.store.conn:
            self.store.conn.execute("INSERT OR REPLACE INTO proofs(obligation_id,status,created_at,data) VALUES(?,?,?,?)",
                                    (obligation_id, status, stamp(), json.dumps(data)))

    def _stored_arrival(self, oid, box, logged):
        """Recover inventory's three original full frames for the same observed opening."""
        from .vision import box_iou

        stages = {"Before it was put down": ("before", "before", "expected_position"),
                  "Person near this dish; handling is unverified": ("putting", "using", "candidate_item"),
                  "Dish left unattended": ("left", "leaving", "candidate_item")}
        with self.store.lock:
            rows = self.store.conn.execute("""SELECT created_at,filename,label,capture FROM evidence
                WHERE obligation_id=? AND kind='snapshot' AND expired=0 AND label IN (?,?,?)
                AND unixepoch(created_at) BETWEEN ? AND ? ORDER BY created_at""",
                (oid, *stages, logged - ALTERNATE_LOOKBACK, logged)).fetchall()
        if len(rows) != 3:
            return None
        panels = {}
        for row in rows:
            key, stage, box_kind = stages[row["label"]]
            try:
                capture = json.loads(row["capture"] or '{}')
            except (TypeError, ValueError):
                return None
            panel_box = capture.get("box") if isinstance(capture, dict) else None
            if (not isinstance(panel_box, list) or len(panel_box) != 4
                    or not all(isinstance(value, (int, float)) and 0 <= value <= 1 for value in panel_box)):
                return None
            if (capture.get("stage") != stage or capture.get("box_kind") != box_kind
                    or box_iou(box, panel_box) < .5):
                return None
            at = parse_stamp(row["created_at"]).timestamp()
            if key in panels or (key == "left" and at != logged):
                return None
            try:
                jpeg = self.media.safe_path(row["filename"]).read_bytes()
            except (OSError, ValueError):
                return None
            panels[key] = {"at": at, "jpeg": jpeg}
        if panels["before"]["at"] < panels["putting"]["at"] < panels["left"]["at"]:
            return panels | {"method": "saved_inventory"}
        return None

    def _alternative(self, oid, box, late_jpeg, late_box, search, deadline):
        """Finish one earlier-window pass. The next pass starts before this one."""
        from .recordings import retained_segments
        from .tracing import alternate_arrival, recorded_detections

        journal = self.store.root / 'journal.db'
        if not journal.is_file():
            return None, search['reason'], None
        cursor, floor = search['cursor'], search['floor']
        if cursor <= floor:
            return None, search['reason'], None
        if time.monotonic() >= deadline:
            return None, search['reason'], search
        first = max(floor, cursor - ALTERNATE_WINDOW)
        segments = retained_segments(self.media.buffer)
        if not segments or segments[0][0] > cursor or segments[-1][1] < floor:
            return None, search['reason'], None
        first = max(first, segments[0][0])
        if first < cursor:
            try:
                with recorded_detections(journal) as connection:
                    proposals = alternate_arrival(connection, segments, box, first, cursor, deadline=deadline,
                                                  require_journal_gap=search['reason'] == JOURNAL_ARRIVAL_GAP)
                    rejected_episode = None
                    for candidate in proposals:
                        if time.monotonic() >= deadline:
                            break
                        if candidate['left']['at'] == rejected_episode:
                            continue
                        checked = self.check(oid, candidate, late_jpeg, box, late_box)
                        if isinstance(checked, dict):
                            return candidate, checked, None
                        if checked not in RECOVERABLE_ARRIVAL and checked not in {
                            "someone is handling something over the spot in the before picture",
                            "things around the dish changed too: it was uncovered, not put down",
                        }:
                            rejected_episode = candidate['left']['at']
            except sqlite3.Error:
                return None, search['reason'], None
        next_search = search | {'cursor': first} if first > max(floor, segments[0][0]) else None
        return None, search['reason'], next_search

    def run_once(self, find: Finder, identify: Callable | None = None, now: datetime | None = None,
                 *, check: Callable | None = None, identify_selected: Callable | None = None) -> int | None:
        """Trace the oldest waiting dish. `find` binds the recording and supports an exclusive
        `earlier_than` arrival cutoff and a shared monotonic `deadline`. It is called
        within one shared deadline. Recoverable failures can move to bounded earlier
        windows. Progress survives process restarts in the proof row.
        `identify(obligation_id, jpeg, dish_box, at)` describes whoever is putting it down and
        returns their box, or None when no person is near the dish (then it is not proof of anyone).
        `identify_selected` receives the checker's person_box keyword AFTER the checked
        proof is saved, so immutable identity predictions can read its readiness. Waiting
        retains the trace and needs both the retry interval and a newer matching late photo."""
        now = now or utcnow()
        if check is not None:
            self.check = check
        item = self.candidate(now)
        if item is None:
            return None
        oid, box = item["id"], json.loads(item["box"])
        late_at = parse_stamp(item["late_at"]).timestamp()
        logged = parse_stamp(item["created_at"]).timestamp()
        folder = self.dir / str(oid)
        with self.store.lock:
            previous = self.store.conn.execute("SELECT status,data FROM proofs WHERE obligation_id=? AND status IN ('waiting','searching')", (oid,)).fetchone()
        found, trace = None, {}
        saved = json.loads(previous["data"]) if previous else {}
        search = saved if previous and previous["status"] == "searching" else None
        if (self.finished == "review" and search and search["reason"] in RECHECK_REPLAY
                and not search.get("journal_replay_checked")):
            search = None  # An earlier installation skipped recorded re-detection.
        if search:
            box = search['box']
        if previous and previous["status"] == "waiting":
            try:
                found = {k: {"at": saved[f"{k}_at"], "jpeg": (folder / f"{k}.jpg").read_bytes()}
                         for k in ("before", "putting", "left")}
                # Inventory may have moved the same obligation meanwhile. Its old pictures
                # still use the original box; only the fresh late photo uses the new one.
                box = saved["box"]
                trace = {k: saved[k] for k in ("method", "left_behind", "arrival_anchor_at") if k in saved}
            except (OSError, KeyError):
                found = None
        deadline = time.monotonic() + TRACE_SECONDS
        earlier_than = None
        try:
            late_box = (json.loads(item["late_capture"] or "{}") or {}).get("box")
            late_jpeg = self.media.safe_path(item["late_file"]).read_bytes()
            checked = search['reason'] if search else None
            while search is None:
                if time.monotonic() >= deadline:
                    checked = "the put-down search reached its time budget"
                    break
                if found is None:
                    found = find(box, logged, late_at,
                                 earlier_than=earlier_than, deadline=deadline)
                    if isinstance(found, dict):
                        trace = {"method": found.get("method"), "left_behind": found.get("putting_action") == "left it behind"}
                        if "arrival_anchor_at" in found:
                            trace["arrival_anchor_at"] = found["arrival_anchor_at"]
                if not isinstance(found, dict):
                    checked = found or "no put-down found"
                    break
                if earlier_than is not None and any(not p["at"] < earlier_than
                        for p in [found["putting"], *found.get("candidates", [])]):
                    checked = "the finder did not return an earlier arrival"
                    break
                if time.monotonic() >= deadline:
                    checked = "the put-down search reached its time budget"
                    break
                checked = self.check(oid, found, late_jpeg, box, late_box) if self.check else {}
                if checked != ALREADY_THERE:
                    break
                # The rejected Before already contains the dish. Its placement must
                # precede that view, not just precede a different frame of this reach.
                earlier_than = found["before"]["at"]
                found = None
            if (self.finished == "review" and self.check and isinstance(checked, str)
                    and (checked in RECOVERABLE_ARRIVAL or checked == UNSTABLE_ARRIVAL or search)
                    and not (search or {}).get("stored_checked")):
                if search:
                    search["stored_checked"] = True
                panels = self._stored_arrival(oid, box, logged)
                if panels:
                    assessment = self.check(oid, panels, late_jpeg, box, late_box)
                    if isinstance(assessment, dict):
                        found, checked = panels, assessment
                        trace = {"method": panels["method"], "left_behind": False}
            if self.check and isinstance(checked, str) and (checked in RECOVERABLE_ARRIVAL or search):
                # The primary finder can consume the whole budget. Persist the
                # alternative before doing any more work in that case.
                search = search or {'cursor': min(logged + 180, late_at, earlier_than or late_at),
                                    'floor': logged - ALTERNATE_LOOKBACK, 'box': box, 'reason': checked,
                                    'stored_checked': True, 'journal_replay_checked': True}
                found, checked, next_search = self._alternative(oid, box, late_jpeg, late_box, search,
                                                                 min(deadline, time.monotonic() + ALTERNATE_SECONDS))
                if next_search:
                    self._save(oid, 'searching', next_search)
                    return oid
                if isinstance(found, dict):
                    trace = {'method': found['method'], 'left_behind': False}
        except InterruptedError:
            raise
        except Exception as error:
            # The oldest dish is always tried first: footage or a photo that cannot be read
            # must close its attempt, or every later dish waits behind it for good.
            self._save(oid, "untraced", {"reason": f"could not read the footage or photos ({type(error).__name__})"})
            shutil.rmtree(folder, ignore_errors=True)
            return oid
        if isinstance(checked, str):
            if checked == INSUFFICIENT_PRESENT and late_at < logged + PRESENT_MINUTES * 60:
                # A short cleanup deadline can fire before the recording has
                # enough settled views. Resume only with a newer matching photo.
                self._save(oid, "waiting", {"reason": checked, "late_at": late_at,
                                            "retry_at": stamp(now + RETRY)})
                return oid
            self._save(oid, "untraced", {"reason": checked})
            shutil.rmtree(folder, ignore_errors=True)
            return oid
        found = found | {k: checked[k] for k in ("before", "putting", "left") if k in checked}
        waiting = checked.get("status") == "waiting"
        person_box = found["putting"].get("person_box")
        args = (oid, found["putting"]["jpeg"], box, datetime.fromtimestamp(found["putting"]["at"], utc.utc))
        moved = checked.get("moved_arrival", False) or saved.get("moved_arrival", False)
        finished = "review" if moved else self.finished
        if identify is not None and identify_selected is None and not waiting and finished == 'ready':
            identified = identify(*args)
            if identified is None:
                self._save(oid, "untraced", {"reason": "nobody near the dish in the put-down picture"})
                return oid
            person_box = person_box or identified
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        for key in ("before", "putting", "left"):
            (folder / f"{key}.jpg").write_bytes(found[key]["jpeg"])
        (folder / "late.jpg").write_bytes(late_jpeg)
        data = {"box": box, "person_box": person_box, "late_box": late_box, "checks": checked.get("checks", {}),
                **{f"{k}_at": found[k]["at"] for k in ("before", "putting", "left")}, "late_at": late_at, **trace}
        if moved:
            data["moved_arrival"] = True
        if waiting:
            data.update(reason=checked["reason"], retry_at=stamp(now + RETRY))
        self._save(oid, "waiting" if waiting else finished, data)
        if identify_selected is not None and not waiting and finished == 'ready':
            # Identity is optional to a checked proof. If describing someone fails, keep the
            # valid unnamed pictures; the prediction must observe their actual ready state.
            identified = identify_selected(*args, person_box=person_box)
            if identified is None:
                self._save(oid, "untraced", {"reason": "nobody near the dish in the put-down picture"})
                shutil.rmtree(folder, ignore_errors=True)
            elif person_box is None:
                data["person_box"] = identified
                self._save(oid, finished, data)
        return oid

    # Seen lately and not picked up since. A dish picked up and not seen since is gone from the counter:
    # someone dealt with it, so its card goes now, not when the record closes. Seen again, it comes back.
    STILL_THERE = """o.archived_at IS NULL AND o.lifecycle='open' AND coalesce(o.last_seen_at,o.created_at)>=?
        AND NOT EXISTS (SELECT 1 FROM house_verdicts v WHERE v.obligation_id=o.id)
        AND NOT EXISTS (SELECT 1 FROM events e WHERE e.id=(SELECT max(id) FROM events WHERE obligation_id=o.id
            AND event IN ('dish_picked_up','dish_moved')) AND e.event='dish_picked_up'
            AND e.created_at>=coalesce(o.last_seen_at,o.created_at))"""

    def items(self, now: datetime | None = None) -> list[dict]:
        """Proofs of dishes still out right now, newest put-down first."""
        now = now or utcnow()
        with self.store.lock:
            rows = self.store.conn.execute(f"""SELECT p.obligation_id id, p.data, p.created_at, o.dishes, o.location, o.resident_id, o.confidence,
                    o.suggested_resident_id, r.name resident_name, g.name guess_name
                FROM proofs p JOIN obligations o ON o.id=p.obligation_id
                LEFT JOIN residents r ON r.id=o.resident_id LEFT JOIN residents g ON g.id=o.suggested_resident_id
                WHERE p.status='ready' AND {self.STILL_THERE}""",
                (stamp(now - STILL_OUT),)).fetchall()
        out = []
        basis = self.store.suggestion_basis([r["id"] for r in rows]) if hasattr(self.store, "suggestion_basis") else {}
        for row in rows:
            data = json.loads(row["data"])
            named = row["confidence"] == "confirmed" and row["resident_id"] is not None
            proof = {'status': 'ready', 'created_at': row['created_at'], 'data': data}
            claims = evidence_claims.proof_claims(row['id'], proof)
            if evidence_claims.proof_retained(proof, now):
                for claim in claims:
                    if evidence_claims.proof_path(self.store.root, row['id'], claim['panel']):
                        claim['image_url'] = evidence_claims.operator_proof_url(claim)
            out.append({"id": row["id"], "claims": claims, "dish": dish_name(json.loads(row["dishes"]), data.get("checks", {}).get("looks_like")), "location": row["location"],
                        "put_down_at": stamp(datetime.fromtimestamp(data["putting_at"], utc.utc)),
                        "late_at": stamp(datetime.fromtimestamp(data["late_at"], utc.utc)),
                        "resident_id": row["resident_id"] if named else None, "resident_name": row["resident_name"] if named else None,
                        "guess_id": row["suggested_resident_id"], "guess_name": row["guess_name"],
                        "guess_basis": basis.get(row["id"]),
                        "image_url": f"/api/proofs/{row['id']}/image?v={row['resident_id'] if named else 0}.{VERSION}"})
        return sorted(out, key=lambda p: p["put_down_at"], reverse=True)

    def _out_rows(self, now: datetime, obligation_id: int | None = None) -> list:
        with self.store.lock:
            return self.store.conn.execute(f"""SELECT o.id, o.created_at, o.timing_known, o.dishes, o.location, o.box, o.resident_id,
                    o.confidence, o.suggested_resident_id, r.name resident_name, g.name guess_name,
                    e.id photo_id, e.filename photo_file, e.created_at photo_at, e.capture photo_capture,
                    p.status search_status, p.created_at search_at, json_extract(p.data,'$.reason') search_reason
                FROM obligations o
                JOIN evidence e ON e.id=(SELECT id FROM evidence WHERE obligation_id=o.id AND kind='snapshot' AND expired=0
                    AND label LIKE ? AND created_at>=o.due_at ORDER BY created_at DESC, id DESC LIMIT 1)
                LEFT JOIN residents r ON r.id=o.resident_id LEFT JOIN residents g ON g.id=o.suggested_resident_id
                LEFT JOIN proofs p ON p.obligation_id=o.id
                WHERE o.box IS NOT NULL AND o.due_at<=? AND {self.STILL_THERE} AND (? IS NULL OR o.id=?)
                  AND NOT EXISTS (SELECT 1 FROM proofs p WHERE p.obligation_id=o.id AND p.status='ready')
                ORDER BY o.created_at, o.id""",
                (LATE_LABEL, stamp(now), stamp(now - STILL_OUT), obligation_id, obligation_id)).fetchall()

    def out_items(self, now: datetime | None = None) -> list[dict]:
        """Dishes still out past their deadline with no proof picture, longest out first.

        The camera photographed each one there after its deadline and has seen it lately, but found no
        picture of who put it down (or is still looking). They are listed so the page matches the kitchen,
        and so a housemate who knows can say whose it is or that it is not a dish. Nobody is named on
        them unless a person picks the name.
        """
        rows = self._out_rows(now or utcnow())
        basis = self.store.suggestion_basis([r["id"] for r in rows]) if hasattr(self.store, "suggestion_basis") else {}
        out = []
        for row in rows:
            named = row["confidence"] == "confirmed" and row["resident_id"] is not None
            claims = [evidence_claims.claim(row['id'], 'late', evidence_claims.PROOF_LABELS['late'][1],
                        row['photo_at'], 'snapshot', image_url=f"/api/evidence/{row['photo_id']}")]
            if row['search_reason']:
                claims.append(evidence_claims.claim(row['id'], 'visibility_gap', 'Use and identity remain unverified',
                                                    row['search_at'], 'proof', reason=row['search_reason']))
            out.append({"id": row["id"], "claims": claims, "dish": dish_name(json.loads(row["dishes"])), "location": row["location"],
                        "out_since": row["created_at"], "timing_known": bool(row["timing_known"]), "photo_at": row["photo_at"],
                        "resident_id": row["resident_id"] if named else None, "resident_name": row["resident_name"] if named else None,
                        "guess_id": row["suggested_resident_id"], "guess_name": row["guess_name"], "guess_basis": basis.get(row["id"]),
                        "search_status": row["search_status"] or "queued", "search_reason": row["search_reason"],
                        # Changes with the photo, the name on it and the design, so a cached copy is never stale.
                        "image_url": f"/api/proofs/out/{row['id']}/image?v={row['photo_id']}.{row['resident_id'] if named else 0}.{VERSION}"})
        return out

    def out_image(self, obligation_id: int) -> bytes:
        """The still-out picture with the name currently on it, drawn once per photo, name and design."""
        row = next(iter(self._out_rows(utcnow(), obligation_id)), None)
        if row is None:
            raise LookupError("This dish is no longer out.")
        named = row["resident_name"] if row["confidence"] == "confirmed" else None
        cached = self.dir / "out" / f"{obligation_id}-{row['photo_id']}-{row['resident_id'] if named else 0}-v{VERSION}.jpg"
        with self.lock:
            if not cached.exists():
                box = (json.loads(row["photo_capture"] or "{}") or {}).get("box") or json.loads(row["box"])
                meta = {"dish": dish_name(json.loads(row["dishes"])), "location": row["location"], "box": box,
                        "timing_known": bool(row["timing_known"]), "out_since": parse_stamp(row["created_at"]).timestamp(),
                        "photo_at": parse_stamp(row["photo_at"]).timestamp()}
                cached.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                tmp = cached.with_suffix(".tmp")
                tmp.write_bytes(render_out(meta, self.media.safe_path(row["photo_file"]).read_bytes(), named))
                tmp.replace(cached)
            return cached.read_bytes()

    def image(self, obligation_id: int) -> bytes:
        item = next((p for p in self.items() if p["id"] == obligation_id), None)
        if item is None:
            raise LookupError("This dish is no longer out.")
        folder = self.dir / str(obligation_id)
        cached = folder / f"collage-live-v{VERSION}-{item['resident_id'] or 0}.jpg"
        with self.lock:
            if not cached.exists():
                with self.store.lock:
                    data = json.loads(self.store.conn.execute("SELECT data FROM proofs WHERE obligation_id=?", (obligation_id,)).fetchone()["data"])
                pictures = {key: (folder / f"{key}.jpg").read_bytes()
                            for key, *_ in evidence_claims.proof_panels(data)}
                meta = data | {"dish": item["dish"], "location": item["location"] or "Kitchen"}
                tmp = cached.with_suffix(".tmp")
                tmp.write_bytes(render(meta, pictures, item["resident_name"]))
                tmp.replace(cached)
            return cached.read_bytes()

    def reject(self, obligation_id: int, reason: str = "wrong_photos") -> None:
        if reason not in {"not_a_dish", "wrong_photos"}:
            raise ValueError("Choose not_a_dish or wrong_photos.")
        with self.store.lock, self.store.conn:
            row = self.store.conn.execute("""SELECT p.data,o.location FROM proofs p JOIN obligations o ON o.id=p.obligation_id
                WHERE p.obligation_id=? AND p.status='ready'""", (obligation_id,)).fetchone()
            if row is None:
                raise LookupError("No proof for this dish.")
            data = json.loads(row["data"])
        embedding = data.get("checks", {}).get("left_embedding")
        if embedding is None and self.check is not None and hasattr(self.check, "embedding"):
            embedding = self.check.embedding((self.dir / str(obligation_id) / "left.jpg").read_bytes(), data["box"])
        now = utcnow()
        with self.store.lock, self.store.conn:
            data.update(reason=reason, rejected_at=stamp(now))
            if not self.store.conn.execute("UPDATE proofs SET status='rejected',data=? WHERE obligation_id=? AND status='ready'",
                                           (json.dumps(data), obligation_id)).rowcount:
                raise LookupError("No proof for this dish.")
            if embedding is not None:
                self.store.conn.execute("INSERT OR REPLACE INTO proof_rejections VALUES(?,?,?,?,?,?)",
                                        (obligation_id, reason, stamp(now), row["location"], json.dumps(data["box"]), json.dumps(embedding)))
            if reason == "not_a_dish":
                self.store._action_locked(obligation_id, "dismiss", note="Not a dish", now=now)
        shutil.rmtree(self.dir / str(obligation_id), ignore_errors=True)

    def cleanup(self, now: datetime | None = None) -> None:
        """Pictures are kept a week; the row stays so the dish is never traced again."""
        now = now or utcnow()
        with self.store.lock:
            old = [r[0] for r in self.store.conn.execute("SELECT obligation_id FROM proofs WHERE created_at<?", (stamp(now - KEEP),))]
        for oid in old:
            shutil.rmtree(self.dir / str(oid), ignore_errors=True)
        # Still-out pictures are only a cache; a newer photo or name gets a new file.
        for cached in (self.dir / "out").glob("*.jpg"):
            if cached.stat().st_mtime < (now - KEEP).timestamp():
                cached.unlink(missing_ok=True)
        # These workers can save pictures without creating a league proof row.
        receipts = (receipt for name in ("transfer-reviews", "activity-reviews")
                    for receipt in (self.store.root / name).glob("*/review.json"))
        for receipt in receipts:
            folder = receipt.parent
            if folder.name.isdecimal() and not any(p.is_symlink() for p in (receipt, folder, folder.parent)):
                try:
                    modified = receipt.stat().st_mtime
                except FileNotFoundError:
                    continue  # The independent transfer worker prunes its expired sources too.
                if modified < (now - KEEP).timestamp():
                    shutil.rmtree(folder, ignore_errors=True)
