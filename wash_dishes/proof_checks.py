from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

from .config import monitoring_areas
from .inventory import area_for, rests_in
from .store import Store
from .verifier import PRODUCE_WORDS, DishVerifier, context_crop
from .vision import box_iou

POSITIVE = ("plate", "bowl", "cup", "mug", "drinking glass", "cooking pot", "frying pan", "fork", "knife", "spoon")
COOKWARE = ("pan", "pot", "cooking pot", "frying pan")
STOVE_WORDS = ("stove", "hob", "cooktop", "burner")
MOVED_COOKWARE = "a pan or pot set down off the stove was likely moved there after cooking; who cooked with it isn't shown"
NEGATIVE = ("soda can", "bottle", "jar", "plastic food container", "spice container", "cardboard box",
            "towel", "sponge", "cutting board", *PRODUCE_WORDS)


@dataclass(frozen=True)
class Thresholds:
    negative_margin: float = 0.05
    same_cosine: float = 0.68
    same_colour: float = 0.15
    before_cosine: float = 0.85
    before_change: float = 0.15
    stacked_change: float = 0.45
    before_same: float = 0.90
    around_change: float = 0.30
    around_visible: float = 0.25
    overlap: float = 0.30
    reach: float = 0.10
    body_cover: float = 0.60
    remembered_cosine: float = 0.97
    remembered_overlap: float = 0.50
    minimum_area_ratio: float = 0.30
    maximum_area_ratio: float = 3.30
    # Gemini's answer to "was this dish already there?".
    already_there: float = 0.50


def _image(jpeg: bytes) -> np.ndarray:
    import cv2
    image = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("could not read a proof picture")
    return image


def _box(box: list) -> bool:
    return (len(box) == 4 and all(np.isfinite(v) for v in box) and all(0 <= v < 1 for v in box[:2])
            and min(box[2:]) > 0 and box[0] + box[2] <= 1.001 and box[1] + box[3] <= 1.001)


def _crop(image: np.ndarray, box: list) -> np.ndarray:
    h, w = image.shape[:2]
    x, y, bw, bh = box
    return image[int(y*h):max(int(y*h)+1, int((y+bh)*h)), int(x*w):max(int(x*w)+1, int((x+bw)*w))]


def colour_similarity(a: np.ndarray, b: np.ndarray) -> float:
    def histogram(image):
        pixels = image.reshape(-1, 3).astype(np.float32) + 1
        chroma = pixels[:, :2] / pixels.sum(axis=1, keepdims=True)
        hist = np.histogram2d(chroma[:, 0], chroma[:, 1], bins=12, range=((0, 1), (0, 1)))[0]
        return hist / hist.sum()
    return float(np.minimum(histogram(a), histogram(b)).sum())


def crop_change(a: np.ndarray, b: np.ndarray) -> float:
    import cv2
    def patch(image):
        resized = cv2.resize(image, (32, 32)).astype(np.float32)
        return resized / max(16, float(resized.mean()))
    return float(np.abs(patch(a) - patch(b)).mean())


def around_change(a: np.ndarray, b: np.ndarray, box: list, people: list[list]) -> tuple[float, float]:
    h, w = a.shape[:2]
    x, y, bw, bh = box
    x1, y1 = max(0, int((x - bw) * w)), max(0, int((y - bh) * h))
    x2, y2 = min(w, int((x + 2 * bw) * w)), min(h, int((y + 2 * bh) * h))
    keep = np.ones((y2 - y1, x2 - x1), bool)
    for bx, by, bbw, bbh in [box, *people]:
        keep[max(0, int(by * h) - y1):max(0, int((by + bbh) * h) - y1), max(0, int(bx * w) - x1):max(0, int((bx + bbw) * w) - x1)] = False
    if not keep.any():
        return 0.0, 0.0
    first, second = (image[y1:y2, x1:x2].astype(np.float32) for image in (a, b))
    first, second = first / max(16, float(first.mean())), second / max(16, float(second.mean()))
    return float(np.abs(first - second).mean(axis=2)[keep].mean()), float(keep.mean())


def _coverage(box: list, other: list) -> float:
    x, y, w, h = box
    px, py, pw, ph = other
    return max(0, min(x+w, px+pw)-max(x, px)) * max(0, min(y+h, py+ph)-max(y, py)) / (w*h)


def _reach(box: list, person: list) -> float:
    x, y, w, h = box
    px, py, pw, ph = person
    return max(px-x-w/2, 0, x+w/2-px-pw) + max(py-y-h/2, 0, y+h/2-py-ph)


def _body(person: list) -> list:
    x, y, w, h = person
    return [x + .2*w, y, .6*w, .8*h]


class ProofChecker:
    def __init__(self, detect: Callable, verifier: DishVerifier, negatives: Callable,
                 store: Store | None = None, *, thresholds: Thresholds = Thresholds(),
                 drying_areas: Callable | None = None, follow_moves: bool = False,
                 already_there: Callable | None = None):
        self.already_there = already_there
        self.detect, self.verifier, self.negatives = detect, verifier, negatives
        self.store, self.thresholds = store, thresholds
        self.drying_areas = drying_areas
        self.follow_moves = follow_moves

    def embedding(self, jpeg: bytes, box: list) -> list[float]:
        return self.verifier.features(_image(jpeg), box).tolist()

    def _remembered(self, obligation_id: int, vector: np.ndarray, box: list) -> str | None:
        if self.store is None:
            return None
        with self.store.lock:
            if not self.store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='proof_rejections'").fetchone():
                return None
            item = self.store.conn.execute("SELECT location FROM obligations WHERE id=?", (obligation_id,)).fetchone()
            if item is None:
                return None
            rows = self.store.conn.execute("SELECT * FROM proof_rejections WHERE reason='not_a_dish' AND location IS ? ORDER BY created_at DESC",
                                           (item["location"],)).fetchall()
        for row in rows:
            if box_iou(box, json.loads(row["box"])) < self.thresholds.remembered_overlap:
                continue
            old = np.asarray(json.loads(row["embedding"]), dtype=np.float32)
            if old.shape != vector.shape:
                continue
            if float(vector @ old) >= self.thresholds.remembered_cosine:
                zone = self.store.settings().get("timezone", "America/Los_Angeles")
                when = datetime.fromisoformat(row["created_at"]).astimezone(ZoneInfo(zone)).strftime("%-I:%M %p")
                return f"looks like the thing marked not a dish at {when}"
        return None

    def _kinds(self, obligation_id: int) -> list[str]:
        if self.store is None:
            return []
        with self.store.lock:
            row = self.store.conn.execute("SELECT dishes FROM obligations WHERE id=?", (obligation_id,)).fetchone()
        return [d["kind"] for d in json.loads(row["dishes"])] if row else []

    def _observed_move(self, obligation_id, found, box, areas):
        destination = area_for(box, areas)
        if self.store is None or destination is None:
            return False
        with self.store.lock:
            return self.store.conn.execute("""
                SELECT 1 FROM events
                WHERE obligation_id=? AND event='dish_moved' AND unixepoch(created_at) BETWEEN ? AND ?
                AND json_extract(data,'$.to.id')=? AND json_extract(data,'$.from.id')<>?
                LIMIT 1
                """, (obligation_id, found["before"]["at"] - 2, found["left"]["at"] + 45,
                      destination["id"], destination["id"])).fetchone() is not None

    def __call__(self, obligation_id: int, found: dict, late_jpeg: bytes, box: list, late_box: list | None) -> dict | str:
        result = self.evaluate(obligation_id, found, late_jpeg, box, late_box)
        if result.get("status") == "rejected":
            return result["reason"]
        if self.already_there:
            before, left = (result.get(key, found[key])["jpeg"] for key in ("before", "left"))
            chance = result["checks"]["already_there"] = self.already_there(before, left, box)
            if chance is not None and chance >= self.thresholds.already_there:
                return "dish already there in the before picture"
        return result

    def evaluate(self, obligation_id: int, found: dict, late_jpeg: bytes, box: list, late_box: list | None) -> dict:
        late_box = late_box if late_box is not None else box
        if not _box(box) or not _box(late_box):
            return {"status": "rejected", "reason": "the dish box is outside the picture", "checks": {}}
        if not found["before"]["at"] < found["putting"]["at"] <= found["left"]["at"]:
            return {"status": "rejected", "reason": "the proof pictures are out of order", "checks": {}}
        area_ratio = late_box[2] * late_box[3] / (box[2] * box[3])
        if not self.thresholds.minimum_area_ratio <= area_ratio <= self.thresholds.maximum_area_ratio:
            reason = "the later dish box changed size too much to establish the same item"
            return {"status": "rejected", "reason": reason,
                    "checks": {"late": {"area_ratio": area_ratio}, "thresholds": vars(self.thresholds), "failures": [reason]}}
        try:
            images = [_image(found[k]["jpeg"]) for k in ("before", "left")] + [_image(late_jpeg)]
        except ValueError as error:
            return {"status": "rejected", "reason": str(error), "checks": {}}
        left = self.verifier.features(images[1], box)
        vectors = self.verifier.embed([context_crop(im, b, scale=1.2, minimum=0) for im, b in zip(images, (box, box, late_box))])
        score = self.verifier.score(left)
        negative = self.negatives(vectors[1])
        remembered = self._remembered(obligation_id, left, box)
        checks = {"left_embedding": left.tolist(), "probe": score[0] if score else None, "negative": negative,
                  "looks_like": negative.get("looks_like"),
                  "remembered": remembered, "thresholds": vars(self.thresholds)}
        reasons = []
        if remembered:
            reasons.append(remembered)
        areas = self.drying_areas() if self.drying_areas else []
        excluded = next(({"id": a["id"], "stage": stage} for stage, b in (("left", box), ("late", late_box))
                         for a in areas if a["role"] in ("clean", "storage") and rests_in(b, a)), None)
        checks["excluded_area"] = excluded
        if excluded:
            reasons.append("dish is in a drying or storage area")
        if score is None:
            reasons.append("the dish checker is not ready")
        elif not score[1]:
            reasons.append("the left picture does not look like a dish")
        elif self.verifier.proof(left) is False:
            reasons.append("not sure enough that it is a dish to show it")
        if negative["margin"] > self.thresholds.negative_margin:
            reasons.append(f"looks more like a {negative['label']} than a dish")

        before_detections = self.detect(found["before"]["jpeg"], box)
        overlap = max((_coverage(box, d["box"]) for d in before_detections if d["kind"] != "person"), default=0)
        change = crop_change(_crop(images[0], box), _crop(images[1], box))
        before_cosine = float(vectors[0] @ vectors[1])
        blocked_before = any(_coverage(box, _body(d["box"])) >= self.thresholds.body_cover
                             for d in before_detections if d["kind"] == "person")
        handled = any(_reach(box, d["box"]) <= self.thresholds.reach for d in before_detections if d["kind"] == "person")
        checks["before"] = {"overlap": overlap, "change": change, "cosine": before_cosine, "blocked": blocked_before, "handled": handled}
        occupied = overlap >= self.thresholds.overlap or before_cosine >= self.thresholds.before_cosine
        if (change < self.thresholds.before_change or before_cosine >= self.thresholds.before_same
                or (occupied and change < self.thresholds.stacked_change)):
            reasons.append("dish already there in the before picture")
        elif handled and (occupied or change < self.thresholds.stacked_change):
            reasons.append("someone is handling something over the spot in the before picture")
        elif blocked_before:
            reasons.append("the spot is hidden in the before picture")
        bodies = [d["box"] for d in before_detections + self.detect(found["left"]["jpeg"], box) if d["kind"] == "person"]
        around, visible = around_change(images[0], images[1], box, bodies)
        checks["before"] |= {"around": around, "around_visible": visible}
        if visible >= self.thresholds.around_visible and around >= self.thresholds.around_change:
            reasons.append("things around the dish changed too: it was uncovered, not put down")
        cookware = negative.get("looks_like") in COOKWARE or any(k in COOKWARE for k in self._kinds(obligation_id))
        moved = cookware and not any(rests_in(box, a) for a in areas
                                     if any(w in f"{a.get('id', '')} {a.get('name', '')}".lower() for w in STOVE_WORDS))
        if not moved and self.follow_moves:
            moved = self._observed_move(obligation_id, found, box, areas)
        if moved and not self.follow_moves:
            reasons.append(MOVED_COOKWARE)

        choices = []
        hidden_frames = 0
        for candidate in [found["putting"], *found.get("candidates", [])]:
            if not found["before"]["at"] < candidate["at"] <= found["left"]["at"]:
                continue
            try:
                _image(candidate["jpeg"])
            except ValueError:
                continue
            detections = self.detect(candidate["jpeg"], box)
            people = [d["box"] for d in detections if d["kind"] == "person"
                      and _reach(box, d["box"]) <= self.thresholds.reach]
            if len(people) != 1:
                continue
            cover = max((_coverage(box, _body(d["box"])) for d in detections if d["kind"] == "person"), default=0)
            visible = max((box_iou(box, d["box"]) for d in detections if d["kind"] != "person"), default=0)
            person_cover = max((_coverage(box, d["box"]) for d in detections if d["kind"] == "person"), default=0)
            if (cover >= self.thresholds.body_cover
                    or (person_cover >= self.thresholds.body_cover and visible < self.thresholds.overlap)):
                hidden_frames += 1
                continue
            choices.append((visible, -cover, candidate["at"], candidate | {"person_box": people[0]}))
        putting = max(choices, key=lambda c: c[:3])[-1] if choices else None
        checks["putting"] = {"usable_frames": len(choices), "hidden_frames": hidden_frames, "at": putting["at"] if putting else None}
        if putting is None:
            reasons.append("no picture shows a person at the dish without their body hiding it")

        late_detections = self.detect(late_jpeg, late_box)
        busy = any(_reach(late_box, d["box"]) <= self.thresholds.reach for d in late_detections if d["kind"] == "person")
        cosine = float(vectors[1] @ vectors[2])
        colour = colour_similarity(_crop(images[1], box), _crop(images[2], late_box))
        checks["late"] = {"cosine": cosine, "colour": colour, "person_at_dish": busy}
        if not busy and (cosine < self.thresholds.same_cosine or colour < self.thresholds.same_colour):
            reasons.append("a different dish is in that spot later")
        checks["failures"] = reasons
        if reasons:
            reason = "dish already there in the before picture" if "dish already there in the before picture" in reasons else reasons[0]
            return {"status": "rejected", "reason": reason, "checks": checks}
        result = {"checks": checks, "putting": putting}
        if moved:
            result["moved_arrival"] = True
        if busy:
            result.update(status="waiting", reason="someone is still at the dish; waiting for a clear later picture")
        return result


def make_check(engine, verifier: DishVerifier, store: Store, *, lock, thresholds: Thresholds = Thresholds(),
               drying_areas: Callable | None = None, follow_moves: bool = False,
               already_there: Callable | None = None) -> ProofChecker:
    def detect(jpeg, box):
        with lock:
            image = _image(jpeg)
            engine._load_detector()
            detections = engine._detect(image)
            h, w = image.shape[:2]
            x, y, bw, bh = box
            x1, y1 = max(0, int((x-bw)*w)), max(0, int((y-bh)*h))
            x2, y2 = min(w, int((x+2*bw)*w)), min(h, int((y+2*bh)*h))
            crop = image[y1:y2, x1:x2]
            if min(crop.shape[:2]) >= 16:
                focused = engine._detect(crop, (x1/w, y1/h, (x2-x1)/w, (y2-y1)/h))
                detections.extend(d for d in focused if d["kind"] != "person")
            return detections

    text_features = None

    def negatives(vector):
        nonlocal text_features
        if text_features is None:
            import open_clip
            import torch
            embed = verifier.embed
            with embed.lock, torch.no_grad():
                embed._load()
                tokens = open_clip.get_tokenizer("ViT-B-32")([f"a photo of a {s} on a kitchen counter." for s in POSITIVE + NEGATIVE]).to(embed._device)
                features = embed._model.encode_text(tokens).float()
                text_features = torch.nn.functional.normalize(features, dim=-1).cpu().numpy()
        scores = text_features @ vector
        negative = int(np.argmax(scores[len(POSITIVE):]))
        return {"label": NEGATIVE[negative], "margin": float(scores[len(POSITIVE)+negative] - scores[:len(POSITIVE)].max()),
                "looks_like": POSITIVE[int(np.argmax(scores[:len(POSITIVE)]))]}

    def areas():
        return [*monitoring_areas(store.settings()), *(drying_areas() if drying_areas else [])]

    return ProofChecker(detect, verifier, negatives, store, thresholds=thresholds, drying_areas=areas,
                        follow_moves=follow_moves, already_there=already_there)
