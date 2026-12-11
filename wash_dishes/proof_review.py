"""An hourly look through the footage for someone USING each new proof's dish, by a small local
vision-language model (Qwen3.5-2B).

The tracer saves a finished proof as 'review', never 'ready',
so it stays off the house page (the dish still shows as a plain still-out card) until this check
passes it to 'ready' or marks it 'vetoed'. Run as `python -m wash_dishes review-proofs` with live
analysis stopped: the model needs the Jetson's GPU memory. The recorder keeps running.

The placement photo may show someone who only moved the dish. Review looks for use
throughout the visit. It requires multiple spaced views from the same observed item
and person tracks, with an appearance check against the saved left and late photos.

On Apple GPUs this model returns NaN in every precision; it runs on CUDA or, slowly, on a CPU.
"""
from __future__ import annotations

import io
import json
import logging
import math
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path

from . import evidence_claims
from .media import atomic_write
from .recordings import retained_segments
from .store import Store, stamp, utcnow
from .tracing import recorded_photos, recording_gaps

log = logging.getLogger(__name__)

HEAD_NAME = "proof-review-head.json"
USING = ("The yellow box outlines one dish. The cyan box outlines one person. What is that person doing with that dish at this moment?\n"
         "A) USING it: eating or drinking from it, cooking in it, stirring it, or serving or scooping food into or out of it.\n"
         "B) HANDLING it: carrying, moving, picking up, setting down, rinsing, washing or loading it, or not touching it at all.\n"
         "Answer with the single letter A or B.")


def crop(jpeg: bytes, dish: Sequence[float] | None, person: Sequence[float] | None, *, min_side: float = 0.45, long: int = 768):
    """The outlined region the model was tested on: dish yellow, person cyan, with surrounding context."""
    from PIL import Image, ImageDraw
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    width, height = image.size
    boxes = [b for b in (dish, person) if b]
    if boxes:
        x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
        x1, y1 = max(b[0] + b[2] for b in boxes), max(b[1] + b[3] for b in boxes)
    else:
        x0, y0, x1, y1 = 0, 0, 1, 1
    cx, cy = (x0 + x1) / 2 * width, (y0 + y1) / 2 * height
    w = max((x1 - x0) * width * 1.5, min_side * width)
    h = max((y1 - y0) * height * 1.5, w * 9 / 16)
    w = min(max(w, h * 16 / 9 * 0.75), width)
    h = min(h, height)
    left, top = min(max(0, cx - w / 2), width - w), min(max(0, cy - h / 2), height - h)
    draw = ImageDraw.Draw(image)
    line = max(3, width // 400)
    for box, colour in ((person, (0, 230, 255)), (dish, (255, 230, 0))):
        if box:
            draw.rectangle([box[0] * width, box[1] * height, (box[0] + box[2]) * width, (box[1] + box[3]) * height], outline=colour, width=line)
    image = image.crop((int(left), int(top), int(left + w), int(top + h)))
    image.thumbnail((long, long))
    return image


class Judge:
    """Load the model on its first question, after the evidence continuity check."""

    def __init__(self, model_dir: Path, head: dict | None = None, *, device: str | None = None, dtype: str | None = None,
                 require_exclusive=None):
        if device == "mps":
            raise ValueError("Qwen3.5 returns NaN on Apple GPUs; use cuda or cpu.")
        self.head, self.model_dir = head, model_dir
        self.device, self.dtype = device, dtype
        self.model = None
        self.require_exclusive = require_exclusive

    def _load(self):
        # The Jetson shares memory between CPU and CUDA. This model needs the
        # analysis memory even on CPU. Unlinked candidates never load it.
        from .vision import refuse_on_mac
        refuse_on_mac()
        if self.require_exclusive is not None:
            self.require_exclusive()
        import torch
        from transformers import AutoModelForImageTextToText, AutoProcessor
        self.torch = torch
        self.device = self.device or ("cuda" if torch.cuda.is_available() else "cpu")
        dtype = self.dtype or ("bfloat16" if self.device == "cuda" else "float32")
        self.processor = AutoProcessor.from_pretrained(str(self.model_dir), local_files_only=True)
        tokenizer = self.processor.tokenizer
        self.answers = [tokenizer.encode(x, add_special_tokens=False)[0] for x in ("A", "B")]
        self.model = AutoModelForImageTextToText.from_pretrained(str(self.model_dir), dtype=getattr(torch, dtype),
                                                                 local_files_only=True).to(self.device).eval()

    def _ensure_loaded(self):
        if self.model is None:
            try:
                self._load()
            except (ValueError, OSError) as error:
                # Loading is a job failure. A missing weight file says nothing
                # about the evidence and must leave the proof held for retry.
                raise RuntimeError("Could not load the local proof review model") from error

    def _inputs(self, images, prompt):
        content = [{"type": "image"} for _ in images] + [{"type": "text", "text": prompt}]
        text = self.processor.apply_chat_template([{"role": "user", "content": content}], add_generation_prompt=True,
                                                  tokenize=False, enable_thinking=False)
        return self.processor(text=[text], images=images, return_tensors="pt").to(self.device)

    def ask(self, images: list, prompt: str, *, layers: Sequence[int] = ()) -> tuple[float, list]:
        self._ensure_loaded()
        torch = self.torch
        inputs = self._inputs(images, prompt)
        with torch.no_grad():
            # Only the last position's answer is read; the full-vocabulary logits for every token cost ~0.5 GB.
            out = self.model(**inputs, output_hidden_states=bool(layers), logits_to_keep=1)
        logits = out.logits[0, -1].float()
        p = torch.softmax(logits[self.answers], 0)[0].item()
        if p != p:  # NaN: the numerics broke; never let that pass or veto a proof by accident
            raise ValueError("The model returned NaN.")
        hidden = [out.hidden_states[i][0, -1].float().cpu().numpy() for i in layers]
        return p, hidden

    def using(self, image) -> float:
        self._ensure_loaded()
        config = self.model.config
        layer = self.head["layer"]
        if config.model_type == "qwen3_5" and layer == config.text_config.num_hidden_layers:
            # The adopted head reads the normalized final token. No generation cache,
            # vocabulary logits or intermediate token states are needed for this score.
            inputs = self._inputs([image], USING)
            with self.torch.inference_mode():
                out = self.model.model(**inputs, output_hidden_states=False, use_cache=False)
                hidden = out.last_hidden_state[0, -1].float().cpu().numpy()
        else:
            _, (hidden,) = self.ask([image], USING, layers=[layer])
        score = head_score(self.head, hidden)
        if not math.isfinite(score):
            raise ValueError("The model returned a nonfinite use score.")
        return score


def head_score(head: dict, hidden) -> float:
    import numpy as np
    z = (np.asarray(hidden, dtype=np.float64) - np.asarray(head["mean"])) / np.asarray(head["scale"])
    return float(1 / (1 + np.exp(-(z @ np.asarray(head["coef"]) + head["intercept"]))))


def load_head(root: Path) -> dict | None:
    try:
        return json.loads((Path(root) / "models" / HEAD_NAME).read_text())
    except (OSError, ValueError):
        return None


REACH = 0.02
VISIT_GAP = 10.0
TRACK_GAP = 2.5
UNTRACKED_ACTOR_GAP = 1.25
MAX_FRAMES = 40
SPACING = 3.0
NOT_USED = "nobody was seen using the dish in the footage, only near it or moving it"
NOBODY = "nobody was near the dish in the footage"
UNLINKED = "the use pictures do not establish the same item and same user"


def _same_actor(actor, previous, people, previous_people, elapsed):
    from .vision import box_iou

    overlap = box_iou(actor['box'], previous['box'])
    track_id, previous_id = actor.get('track_id'), previous.get('track_id')
    if track_id is not None and previous_id is not None:
        if track_id != previous_id or overlap < .2:
            return False
    elif elapsed > UNTRACKED_ACTOR_GAP or overlap < .5:
        return False
    # Tracker IDs can follow the wrong person through a crossing.
    return (not any(p is not previous and box_iou(actor['box'], p['box']) >= .2 for p in previous_people)
            and not any(p is not actor and box_iou(previous['box'], p['box']) >= .2 for p in people))


def _use_tracks(frames, box):
    """Associate visible journal observations. Occlusion, a rival dish or a track break starts over."""
    from .proof_checks import _body, _coverage
    from .putdown import FAMILIES, _matches, _reach
    from .vision import box_iou

    last_at, last_item, last_actor = float('-inf'), None, None
    last_people = []
    actor_id = None
    item_run, actor_run = 0, 0
    item_span, actor_span = None, None
    for frame in frames:
        at, detections = frame['at'], frame['detections']
        people = [d for d in detections if d['kind'] == 'person']
        dishes = [d for d in detections if _matches(d, box, None) and d['score'] >= .3
                  and box_iou(d['box'], box) >= .45]
        item = max(dishes, key=lambda d: box_iou(d['box'], box), default=None)
        dish_box = item['box'] if item else box
        near = [d for d in people if _reach(dish_box, d['box']) <= REACH]
        if near:
            # A second nearby vessel or a body over the target could hide a swap.
            rivals = [d for d in detections if d is not item and d['score'] >= .3 and d['kind'] != 'person'
                      and _reach(dish_box, d['box']) <= .05 and box_iou(dish_box, d['box']) < .65
                      and (item is None or FAMILIES.get(d['kind']) == FAMILIES.get(item['kind']))]
        else:
            rivals = [d for d in dishes if d is not item and box_iou(d['box'], dish_box) < .65]
        actor = near[0] if len(near) == 1 and near[0]['score'] >= .3 else None
        visible = item and not rivals and not any(_coverage(dish_box, _body(p['box'])) > .4 for p in people)
        linked_item = (visible and last_item and at - last_at <= TRACK_GAP
                       and FAMILIES.get(item['kind']) == FAMILIES.get(last_item['kind'])
                       and box_iou(last_item['box'], dish_box) >= .4)
        if not linked_item:
            item_run += 1
            item_span = [at, at] if visible else None
        else:
            item_span[1] = at
        current_id = actor.get('track_id') if actor else None
        conflicting_id = current_id is not None and actor_id is not None and current_id != actor_id
        if (not linked_item or not actor or not last_actor or conflicting_id
                or not _same_actor(actor, last_actor, people, last_people, at - last_at)):
            actor_run += 1
            actor_span = [at, at] if actor else None
            actor_id = current_id
        else:
            actor_span[1] = at
            if current_id is not None:
                actor_id = current_id
        last_at, last_item, last_actor = at, item if visible else None, actor
        last_people = people
        proposals = sorted((p for p in near if p['score'] >= .3), key=lambda p: _reach(dish_box, p['box']))
        for person in proposals[:2]:
            yield {'at': at, 'person_box': person['box'], 'dish_box': dish_box,
                   'track': (item_run, actor_run) if visible and actor else None,
                   'item_span': item_span, 'actor_span': actor_span}


def _spread(frames, count=MAX_FRAMES):
    """Take endpoints and fill the widest active-time gaps across all visits."""
    from .story_use import scan_order

    groups, last = [], None
    for frame in frames:
        if (last is None or frame['at'] - last['at'] > VISIT_GAP
                or frame['track'] != last['track']):
            groups.append([])
        if not groups[-1] or frame['at'] == last['at'] or frame['at'] - groups[-1][-1]['at'] >= 1.0:
            groups[-1].append(frame)
        last = frame
    if not groups:
        return []
    spread = []
    for i in scan_order(len(groups)):
        visit = groups[i]
        inner = [f for f in visit if not f.get('actor_span')
                 or f['actor_span'][0] + 2 <= f['at'] <= f['actor_span'][1] - 2]
        boundary = [f for f in visit if f.get('actor_span')
                    and not f['actor_span'][0] + 2 <= f['at'] <= f['actor_span'][1] - 2]
        ordered = [batch[j] for batch in (inner, boundary) for j in scan_order(len(batch))]
        spread.append(iter(ordered))
    picked = []
    while len(picked) < count:
        before = len(picked)
        for visit in spread:
            for _ in range(min(3, count - len(picked))):
                frame = next(visit, None)
                if frame is not None:
                    picked.append(frame)
        if len(picked) == before:
            break
    return sorted(picked, key=lambda f: f['at'])


class RecordedMoments:
    """Read track proposals separately from the original images they would decode."""

    def __init__(self, journal, buffer: Path):
        self.journal = journal
        self.buffer = buffer
        self.segments = None

    def proposals(self, box, start, end, proof=None):
        tracks = _use_tracks(self.journal.frames(start, end), box)
        if proof is None:
            return _spread(tracks)
        frames = list(tracks)  # The run endpoints are final once the whole journal has been visited.
        selected = _spread(frames)
        if len(selected) == MAX_FRAMES:
            # Retain the regular sample, including potential later users. Reserve
            # a few additional decodes for an anchored run a busy kitchen can hide.
            extra = _spread((f for f in frames if _anchored(f, proof)), count=12)
            chosen = {id(f) for f in selected}
            selected.extend(f for f in extra if id(f) not in chosen)
            selected.sort(key=lambda f: f['at'])
        return selected

    def __call__(self, box: list[float], start: float, end: float) -> list[dict]:
        return self.read(self.proposals(box, start, end), start, end)

    def read(self, picks, t0, t1):
        if self.segments is None:
            self.segments = retained_segments(self.buffer)
        gaps = recording_gaps(self.segments, t0, t1)
        photos = recorded_photos(self.segments, dict.fromkeys(frame['at'] for frame in picks),
                                deadline=time.monotonic() + 120)
        out = []
        for frame in picks:
            original_at = frame['at']
            if original_at in photos:
                at, jpeg = photos[original_at]
                # A filesystem-detected recording gap always breaks continuity.
                interval = sum(g['end'] <= at for g in gaps)
                lower = gaps[interval - 1]['end'] if interval else t0
                upper = gaps[interval]['start'] if interval < len(gaps) else t1
                track = (*frame['track'], interval) if frame['track'] is not None and lower <= at <= upper else None
                span = frame['item_span']
                span = [max(lower, span[0]), min(upper, span[1])] if track is not None else None
                actor = frame['actor_span']
                actor = [max(lower, actor[0]), min(upper, actor[1])] if track is not None else None
                out.append(frame | {'at': at, 'jpeg': jpeg, 'track': track, 'item_span': span, 'actor_span': actor})
        return out


def footage_moments(journal, buffer: Path) -> RecordedMoments:
    return RecordedMoments(journal, buffer)


def _same_view(first, second):
    """Tight crop agreement supplements observed continuity. Similar surroundings do not count."""
    from .proof_checks import colour_similarity, crop_change

    return crop_change(first, second) <= .30 and colour_similarity(first, second) >= .38


def _anchored(frame, data):
    if frame.get('track') is None:
        return False
    left, span = data.get('left_at'), frame.get('item_span')
    if left is not None and (span is None or not span[0] - 1.25 <= left <= span[1] + 1.25):
        return False
    # An earlier candidate must also be the item seen after the deadline.
    return data.get('method') not in ('earlier_clear_sighting', 'saved_inventory', 'moved_origin') or (span is not None and data['late_at'] <= span[1] + 1.25)


def judge_proof(judge: Judge, data: dict, moments: Callable, *, reference: list | None = None) -> dict:
    """Select a coherent pair for the latest plausible use, or leave the attribution unknown."""
    from .proof_checks import _crop, _image

    if judge.head is None:
        raise ValueError("No adopted head (models/proof-review-head.json).")
    threshold, need = judge.head["threshold"], max(2, judge.head.get("min_frames", 2))
    box, start, end = data["box"], data["before_at"], data["late_at"]
    skipped = 0
    if isinstance(moments, RecordedMoments):
        proposals = moments.proposals(box, start, end, data)
        # Decoding can split or shorten a journal track at a recording gap. It
        # cannot make a track reach an observation it never reached originally.
        if any(_anchored(frame, data) for frame in proposals):
            # A later different actor can veto attribution. Keep every proposal.
            frames = moments.read(proposals, start, end)
        else:
            frames = []
            skipped = len(proposals)
    else:
        frames = moments(box, start, end)
    if "use_before" in data:
        frames = [frame for frame in frames if frame["at"] < data["use_before"]]
    if not any(_anchored(frame, data) for frame in frames):
        scores = {"using": [], "frames": len(frames), "scored": 0, "clear": None, "linked": 0}
        if skipped:
            scores["unlinked_journal_proposals"] = skipped
        return {"scores": scores, "passed": False, "threshold": threshold, "uses": [],
                "reason": UNLINKED if frames or skipped else NOBODY}
    clear = []
    for frame in frames:
        using = judge.using(crop(frame["jpeg"], frame.get("dish_box", data["box"]), frame["person_box"]))
        if not math.isfinite(using):
            raise ValueError("The proof review head returned an invalid score.")
        if using >= threshold:
            clear.append(frame | {"using": using})
    latest = max(clear, key=lambda f: f['at'], default=None)
    track = latest.get('track') if latest is not None else None
    eligible = []
    if latest is not None and reference and _anchored(latest, data):
        views = []
        for frame in clear:
            actor_span = frame.get('actor_span')
            # Wall-clock placement in a TS segment is estimated. Stay inside
            # the actor's observed run so a sample near a handoff cannot count.
            if frame.get('track') != track or (actor_span and not actor_span[0] + 2 <= frame['at'] <= actor_span[1] - 2):
                continue
            view = _crop(_image(frame["jpeg"]), frame.get('dish_box', data['box']))
            if all(_same_view(view, ref) for ref in reference):
                views.append((frame, view))
        if views:
            newest, view = max(views, key=lambda v: v[0]['at'])
            eligible = [frame for frame, picture in views
                        if newest['at'] - frame['at'] >= SPACING and _same_view(picture, view)]
            eligible.append(newest)

    def spaced_count(choices):
        count, prior = 0, float('-inf')
        for frame in sorted(choices, key=lambda f: f['at']):
            if frame['at'] - prior >= SPACING:
                count += 1
                prior = frame['at']
        return count

    linked, spaced = spaced_count(eligible), spaced_count(clear)
    uses = [max(eligible[:-1], key=lambda f: f['using']), eligible[-1]] if linked >= 2 else []
    passed = linked >= need
    reason = None if passed else NOBODY if not frames else NOT_USED if spaced < need else UNLINKED
    return {"scores": {"using": [round(f["using"], 4) for f in uses], "frames": len(frames),
                       "scored": len(frames), "clear": len(clear), "linked": linked},
            "passed": passed, "threshold": threshold, "uses": uses if passed else [], "reason": reason}


def judge_moved_proof(judge, data, moments, origins):
    from .proof_checks import _crop, _image
    from .proof_move import LATER_HANDLING, ORIGIN_LOOKBACK, UNRESOLVED_MOVE
    from .putdown import JOURNAL_SAMPLE_GAP, _matches, _reach

    def withhold(reason):
        return {"passed": False, "uses": [], "scores": {}, "reason": reason}

    if not origins:
        return withhold(UNRESOLVED_MOVE)
    intervals = [(data["left_at"], data["late_at"], data["box"])]
    for index, origin in enumerate(origins):
        if index:
            downstream = origins[index - 1]
            intervals.append((origin.arrived_at, downstream.at, downstream.box))
        source = {"box": origin.box, "before_at": origin.at - ORIGIN_LOOKBACK, "left_at": origin.at,
                  "late_at": origin.at, "use_before": origin.pickup_at - SPACING, "method": "moved_origin"}
        reference = _crop(_image(origin.jpeg), origin.box)
        verdict = judge_proof(judge, source, moments, reference=[reference])
        if verdict["passed"] or verdict["scores"].get("clear"):
            break
    verdict["move_chain"] = [{"area": step.area, "box": step.box, "at": step.at, "pickup_at": step.pickup_at}
                             for step in origins]
    if not verdict["passed"]:
        return verdict

    # The source user cannot own the later dish if the footage leaves another
    # use possible after the move. A reach is enough to abstain.
    for start, end, box in intervals:
        previous = start
        for frame in moments.journal.frames(start, end):
            if frame["at"] - previous > JOURNAL_SAMPLE_GAP or (
                frame["at"] > start + 2 and any(d["kind"] == "person" and d["score"] >= .3
                                                and _reach(box, d["box"]) <= REACH for d in frame["detections"])
            ):
                return verdict | withhold(LATER_HANDLING)
            previous = frame["at"]
        if end - previous > JOURNAL_SAMPLE_GAP or recording_gaps(moments.segments, start, end):
            return verdict | withhold(LATER_HANDLING)

    first = verdict["uses"][0]
    earliest = max(first["item_span"][0], first["at"] - 60)
    views = []
    for frame in moments.journal.frames(earliest, first["at"] - 1):
        dishes = [d["box"] for d in frame["detections"] if _matches(d, origin.box, None)]
        nearby = any(d["kind"] == "person" and _reach(origin.box, d["box"]) <= REACH
                     for d in frame["detections"])
        if len(dishes) == 1 and not nearby:
            views.append(frame["at"])
    samples = recorded_photos(moments.segments, views[-8:], deadline=time.monotonic() + 15)
    for at, jpeg in sorted(samples.values(), reverse=True):
        if at < first["at"] and _same_view(_crop(_image(jpeg), origin.box), reference):
            return verdict | {"source_before": {"at": at, "jpeg": jpeg, "box": origin.box}}
    return verdict | withhold("no clear picture of the dish at its earlier spot before the observed use")


def review(root: Path, store: Store, judge: Judge, moments: Callable, *, find_moved_origin=None) -> list[dict]:
    """Judge every proof waiting for review; pass it to 'ready' with its use pictures, or mark it 'vetoed'."""
    folder = Path(root) / "proofs"
    with store.lock:
        rows = store.conn.execute("SELECT obligation_id, data FROM proofs WHERE status='review' ORDER BY obligation_id").fetchall()
    results = []
    for row in rows:
        oid, data = row["obligation_id"], json.loads(row["data"])
        if data.get("moved_arrival") and find_moved_origin is None:
            continue
        try:
            pictures = folder / str(oid)
            if not pictures.is_dir():
                raise OSError("the proof pictures are gone")
            from .proof_checks import _crop, _image

            try:
                left_jpeg = (pictures / "left.jpg").read_bytes()
                reference = [_crop(_image(jpeg), box)
                             for jpeg, box in ((left_jpeg, data['box']),
                                               ((pictures / "late.jpg").read_bytes(), data.get('late_box') or data['box']))]
            except ValueError as error:
                raise OSError('a saved proof picture is unreadable') from error
            if data.get("moved_arrival"):
                original_before = pictures / "before-move.jpg"
                before_jpeg = (original_before if original_before.is_file() else pictures / "before.jpg").read_bytes()
                verdict = judge_moved_proof(judge, data, moments, find_moved_origin(data, before_jpeg, left_jpeg))
            else:
                verdict = judge_proof(judge, data, moments, reference=reference)
        except OSError as error:
            # Like the tracer: what cannot be read closes the proof, or it would pause analysis every hour.
            verdict = {"passed": False, "uses": [], "scores": {}, "reason": f"could not read the footage or pictures ({error})"}
        except ValueError as error:
            # Leave it waiting: a broken run must neither publish nor discard a proof.
            log.warning("Proof %s left for the next review: %s", oid, error)
            results.append({"id": oid, "error": str(error)})
            continue
        uses = verdict.pop("uses")
        source_before = verdict.pop("source_before", None)
        status = "ready" if uses else "vetoed"
        if uses:
            required = evidence_claims.personal_deadline(store, oid, uses[-1]["at"])
            if data["late_at"] < required:
                # Capture runs on whole-second camera timestamps. Never reuse an earlier picture.
                data.update(required_late_at=required, retry_at=stamp(datetime.fromtimestamp(math.ceil(required), timezone.utc)))
                status, uses = "waiting", []
                verdict.update(passed=False, reason="the dish was used again and needs a new after-deadline picture")
        data["review"] = verdict | {"at": stamp(utcnow())}
        if uses:
            data.update(using_at=[f["at"] for f in uses], using_boxes=[f["person_box"] for f in uses],
                        using_dish_boxes=[f.get("dish_box", data["box"]) for f in uses],
                        person_box=uses[-1]["person_box"])
            if source_before:
                data.update(before_at=source_before["at"], before_box=source_before["box"])
        else:
            data["reason"] = verdict["reason"]
        with store.lock, store.conn:
            saved = store.conn.execute("UPDATE proofs SET status=?, data=? WHERE obligation_id=? AND status='review' AND data=?",
                                       (status, json.dumps(data), oid, row['data']))
            if not saved.rowcount:
                continue
            if uses:
                if source_before:
                    atomic_write(original_before, before_jpeg)
                    atomic_write(pictures / "before.jpg", source_before["jpeg"])
                for n, frame in enumerate(uses, 1):
                    atomic_write(folder / str(oid) / f"using{n}.jpg", frame["jpeg"])
                # Drop the mover's automated guess while preserving human labels entered through the API.
                store.conn.execute('DELETE FROM person_samples WHERE obligation_id=? AND resident_id IS NULL', (oid,))
                store._set_suggestion(oid, None, None)
        results.append({"id": oid, "status": status, **verdict})
    return results
