from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

from .remembered import unit_embedding
from .store import Store, stamp

CLIP_NAME = "clip-vit-b32-laion2b.safetensors"
PROBE_NAME = "dish-probe.json"
KITCHEN_PROBE_NAME = "dish-probe-kitchen.json"
KITCHEN_L2 = 1e-3
KEEP_DISHES = 0.95
KEEP_PROOF = 0.80
MIN_EXAMPLES = 60
MIN_AUC = 0.7
FOLDS = 5
DISH_WORDS = ('plate', 'bowl', 'cup', 'mug', 'drinking glass', 'cooking pot', 'frying pan', 'fork', 'knife', 'spoon', 'cookware lid')
PRODUCE_WORDS = ('lemon', 'lime', 'orange fruit', 'apple', 'onion', 'piece of fruit', 'round vegetable')
NON_DISH_WORDS = ('soda can', 'capped bottle', 'jar', 'plastic food container', 'kitchen scale',
                  'empty stove burner', 'empty sink basin', 'spice container', 'cardboard box', 'towel',
                  'sponge', 'cutting board', *PRODUCE_WORDS)
NEGATIVE_MARGIN = .05
log = logging.getLogger(__name__)


def context_crop(image: Any, box: Sequence[float], scale: float = 2.0, minimum: float = 0.035) -> Any:
    height, width = image.shape[:2]
    x, y, w, h = box
    cx, cy = (x + w / 2) * width, (y + h / 2) * height
    side = max(w * width, h * height, minimum * width) * scale
    left, top = int(max(0, cx - side / 2)), int(max(0, cy - side / 2))
    right, bottom = int(min(width, cx + side / 2)), int(min(height, cy + side / 2))
    return image[top:bottom, left:right]


class Embedder:

    def __init__(self, root: Path):
        self.path = Path(root) / "models" / CLIP_NAME
        self.lock = threading.Lock()
        self._model = self._preprocess = self._device = None

    @property
    def available(self) -> bool:
        return self.path.is_file()

    def _load(self) -> None:
        if self._model is not None:
            return
        from .vision import refuse_on_mac
        refuse_on_mac()
        import open_clip
        import torch
        self._device = "cuda" if torch.cuda.is_available() else "cpu"
        model, _, preprocess = open_clip.create_model_and_transforms("ViT-B-32", pretrained=str(self.path))
        model = model.eval().to(self._device)
        self._model = model.half() if self._device == "cuda" else model
        self._preprocess = preprocess

    def __call__(self, crops: list[Any]) -> np.ndarray:
        import cv2
        import torch
        from PIL import Image
        with self.lock:
            self._load()
            batch = torch.stack([self._preprocess(Image.fromarray(cv2.cvtColor(c, cv2.COLOR_BGR2RGB))) for c in crops]).to(self._device)
            with torch.no_grad():
                features = self._model.encode_image(batch.half() if self._device == "cuda" else batch).float()
            return torch.nn.functional.normalize(features, dim=-1).cpu().numpy()


def fit_probe(X: np.ndarray, y: np.ndarray, *, l2: float = 3e-3, steps: int = 25) -> tuple[np.ndarray, float]:
    A = np.c_[X, np.ones(len(X))]
    w = np.zeros(A.shape[1])
    penalty = np.full(A.shape[1], l2)
    penalty[-1] = 0.0
    for _ in range(steps):
        p = 1 / (1 + np.exp(-np.clip(A @ w, -30, 30)))
        gradient = A.T @ (p - y) / len(y) + penalty * w
        hessian = (A * (p * (1 - p))[:, None]).T @ A / len(y) + np.diag(penalty + 1e-9)
        step = np.linalg.solve(hessian, gradient)
        w -= step
        if np.abs(step).max() < 1e-6:
            break
    return w[:-1], float(w[-1])


def probability(X: np.ndarray, weights: np.ndarray, bias: float) -> np.ndarray:
    return 1 / (1 + np.exp(-np.clip(X @ weights + bias, -30, 30)))


def auc(scores: np.ndarray, y: np.ndarray) -> float:
    order = np.argsort(scores, kind="stable")
    ranks = np.empty(len(scores))
    ranks[order] = np.arange(1, len(scores) + 1)
    positives, negatives = int(y.sum()), int(len(y) - y.sum())
    return float((ranks[y == 1].sum() - positives * (positives + 1) / 2) / (positives * negatives))


def train(X: np.ndarray, y: np.ndarray, *, l2: float = 3e-3) -> dict | None:
    positives, negatives = int(y.sum()), int(len(y) - y.sum())
    if min(positives, negatives) < MIN_EXAMPLES:
        return None
    held = np.zeros(len(y))
    for fold in np.array_split(np.arange(len(y)), FOLDS):
        rest = np.setdiff1d(np.arange(len(y)), fold)
        if len(set(y[rest])) < 2:
            return None
        held[fold] = probability(X[fold], *fit_probe(X[rest], y[rest], l2=l2))
    quality = auc(held, y)
    threshold, proof_threshold = (float(np.sort(held[y == 1])[int((1 - keep) * positives)]) for keep in (KEEP_DISHES, KEEP_PROOF))
    kept, shown = held >= threshold, held >= proof_threshold
    weights, bias = fit_probe(X, y, l2=l2)
    return {"weights": [round(float(v), 6) for v in weights], "bias": round(bias, 6), "threshold": round(threshold, 6),
            "proof_threshold": round(proof_threshold, 6), "examples": {"dish": positives, "not_dish": negatives},
            "held_out": {"auc": round(quality, 4), "dishes_kept": round(float(kept[y == 1].mean()), 4),
                         "mistakes_dropped": round(float((~kept[y == 0]).mean()), 4), "precision": round(float(y[kept].mean()), 4),
                         "proof_mistakes_dropped": round(float((~shown[y == 0]).mean()), 4)}}


class DishVerifier:

    def __init__(self, root: Path, embedder: Callable[[list[Any]], np.ndarray] | None = None):
        self.root = Path(root)
        self.embed = embedder or Embedder(self.root)
        self.path = self.root / "models" / PROBE_NAME
        self.kitchen_path = self.root / "models" / KITCHEN_PROBE_NAME
        self._loaded: dict[Path, tuple[float, dict | None]] = {}
        self._negative_text = None

    def _load(self, path: Path) -> dict | None:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            self._loaded.pop(path, None)
            return None
        if path not in self._loaded or self._loaded[path][0] != mtime:
            try:
                saved = json.loads(path.read_text())
                weights = np.asarray(saved['weights'], dtype=np.float32)
                if (weights.ndim != 1 or not len(weights) or not np.isfinite(weights).all()
                        or not np.isfinite(saved['bias']) or not 0 <= saved['threshold'] <= 1):
                    raise ValueError('Invalid probe parameters')
                probe = saved | {"weights": weights}
            except (OSError, ValueError, KeyError, TypeError):
                probe = None
            self._loaded[path] = (mtime, probe)
        return self._loaded[path][1]

    def probe(self) -> dict | None:
        return self._load(self.path)

    def kitchen(self) -> dict | None:
        return self._load(self.kitchen_path)

    @property
    def ready(self) -> bool:
        return getattr(self.embed, "available", True) and self.probe() is not None

    def features(self, image: Any, box: Sequence[float]) -> np.ndarray:
        return self.embed([context_crop(image, box)])[0]

    def score(self, vector: np.ndarray) -> tuple[float, bool] | None:
        probe = self.probe()
        if probe is None:
            return None
        value = _value(probe, vector)
        kitchen = self.kitchen()
        if self.kitchen_path.exists() and kitchen is None:
            return None
        if not np.isfinite(value):
            return None
        return value, value >= probe["threshold"] and (kitchen is None or _value(kitchen, vector) >= kitchen["threshold"])

    def negative(self, image: Any, box: Sequence[float]) -> dict | None:
        if not isinstance(self.embed, Embedder):
            return None
        import open_clip
        import torch
        if self._negative_text is None:
            with self.embed.lock, torch.no_grad():
                self.embed._load()
                tokens = open_clip.get_tokenizer('ViT-B-32')([f'a photo of a {word} on a kitchen counter.' for word in DISH_WORDS + NON_DISH_WORDS]).to(self.embed._device)
                features = self.embed._model.encode_text(tokens).float()
                self._negative_text = torch.nn.functional.normalize(features, dim=-1).cpu().numpy()
        vector = self.embed([context_crop(image, box, scale=1.2, minimum=0)])[0]
        scores = self._negative_text @ vector
        index = int(np.argmax(scores[len(DISH_WORDS):]))
        return {'label': NON_DISH_WORDS[index], 'margin': float(scores[len(DISH_WORDS)+index]-scores[:len(DISH_WORDS)].max()),
                'embedding': vector.tolist()}

    def empty_spot(self, image: Any, box: list[float], areas: list[dict]) -> bool:
        import cv2

        from .inventory import area_for
        from .vision import LocalVision
        area = area_for(box, areas)
        if area is None:
            return False
        path = self.root / 'references' / f"{area['id']}.npy"
        if not path.is_file():
            return False
        reference = np.load(path, allow_pickle=False)
        engine = LocalVision(self.root)
        engine._cv, engine._np = cv2, np
        current = engine._zone_texture(image, area['box'])
        if reference.shape != current.shape or not np.isfinite(reference).all():
            return False
        ax, ay, aw, ah = area['box']
        rows, cols = current.shape
        x, y, w, h = box
        if x < ax or y < ay or x+w > ax+aw or y+h > ay+ah:
            return False
        left, right = int((x-ax)/aw*cols), int((x+w-ax)/aw*cols)
        top, bottom = int((y-ay)/ah*rows), int((y+h-ay)/ah*rows)
        difference = np.abs(current[top:bottom, left:right]-reference[top:bottom, left:right])
        return difference.size >= 16 and float(difference.mean()) < 1 and float((difference > 10).mean()) < .005

    def proof(self, vector: np.ndarray) -> bool | None:
        kitchen = self.kitchen()
        return None if kitchen is None else _value(kitchen, vector) >= kitchen.get("proof_threshold", kitchen["threshold"])


def _value(probe: dict, vector: np.ndarray) -> float:
    return float(probability(vector[None, :], probe["weights"], probe["bias"])[0])


def store_hook(verifier: DishVerifier, store: Store, *, threshold: float | None = None) -> Callable[[Any, list[float]], dict | None]:
    def verify(image: Any, box: list[float]) -> dict | None:
        try:
            if not verifier.ready:
                log.warning('New dish deferred: verifier model/probe is unavailable')
                return {'dish': None, 'score': None, 'reason': 'Verifier model/probe unavailable'}
            vector = verifier.features(image, box)
            from .inventory import area_for
            remembered = store.remembered_match(vector.tolist(), area_for(box, store.settings()['areas']))
            if remembered:
                return {'dish': None, 'score': None, 'reason': f"Remembered object #{remembered['id']} (similarity {remembered['similarity']:.6f}); awaiting review"}
            scored = verifier.score(vector)
            negative = verifier.negative(image, box) if scored and scored[1] else None
            tight_embedding = negative.get('embedding') if negative else None
            if tight_embedding is not None:
                tight_embedding = unit_embedding(tight_embedding)
            empty = verifier.empty_spot(image, box, store.settings()['areas']) if scored and scored[1] else False
        except Exception as error:
            log.warning('New dish deferred: verifier failed (%s)', type(error).__name__)
            return {'dish': None, 'score': None, 'reason': f'Verifier failed ({type(error).__name__})'}
        if scored is None:
            return {'dish': None, 'score': None, 'reason': 'Verifier returned no score'}
        value, dish = scored
        reason = 'accepted' if dish else 'dish probe rejected'
        if negative and negative['margin'] > NEGATIVE_MARGIN:
            dish, reason = False, f"Looks like {negative['label']}"
        if empty:
            dish, reason = False, 'Matches the empty-area reference at this spot'
        if threshold is not None:
            dish = value >= threshold
        sample = store.add_dish_sample(vector.tolist(), value, tight_embedding=tight_embedding)
        return {"dish": dish, "score": round(value, 4), "sample": sample, "reason": reason}
    return verify


def examples(root: Path, store: Store, detect: Callable[[bytes], tuple[Any, list[dict]]], embed: Callable[[list[Any]], np.ndarray],
             *, holdout: Sequence[tuple[datetime, datetime]] = ()) -> tuple[np.ndarray, np.ndarray]:
    from .vision import box_iou
    holdout = _windows(root, holdout)
    rows: list[tuple[str, np.ndarray, int]] = []
    labels = Path(root) / "dataset" / "labels"
    for path in sorted(labels.glob("*.json")) if labels.exists() else []:
        try:
            item = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        at = datetime.fromisoformat(item["created_at"])
        review = item.get('review', {})
        reviewed = review.get('verdict') in ('dish', 'not_dish') and review.get('box')
        if (item.get("status") != "labeled" and not reviewed) or item.get("holdout") or any(start <= at <= end for start, end in holdout):
            continue
        image_path = Path(root) / "dataset" / "images" / f"{item['id']}.jpg"
        if not image_path.exists():
            continue
        truth = [b["box"] for b in item["boxes"] if b["kind"] != "person"]
        image, found = detect(image_path.read_bytes())
        judged = []
        if item.get('status') != 'labeled':
            judged.append((review['box'], int(review['verdict'] == 'dish')))
        else:
            for detection in found:
                if detection['kind'] == 'person':
                    continue
                overlap = max((box_iou(detection["box"], t) for t in truth), default=0.0)
                if overlap >= 0.3 or overlap < 0.1:
                    judged.append((detection["box"], int(overlap >= 0.3)))
            for original in item.get('predicted', []):
                box = original['box']
                if (original['kind'] != 'person'
                        and max((box_iou(box, t) for t in truth), default=0.0) < .1
                        and max((box_iou(box, b) for b, _ in judged), default=0.0) < .3):
                    judged.append((box, 0))
        if judged:
            vectors = embed([context_crop(image, box) for box, _ in judged])
            rows.extend((item["created_at"], vector, label) for vector, (_, label) in zip(vectors, judged))
    for sample in store.labeled_dish_samples():
        at = datetime.fromisoformat(sample["created_at"])
        if not any(start <= at <= end for start, end in holdout):
            rows.append((sample["created_at"], np.asarray(sample["embedding"], dtype=np.float32), sample["label"]))
    rows.sort(key=lambda row: row[0])
    if not rows:
        return np.zeros((0, 512), np.float32), np.zeros(0)
    return np.stack([row[1] for row in rows]), np.array([row[2] for row in rows], dtype=float)


def _windows(root: Path, holdout: Sequence[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    path = Path(root) / "dataset" / "evaluation-windows.json"
    saved = json.loads(path.read_text()) if path.exists() else []
    return [*holdout, *((datetime.fromisoformat(start), datetime.fromisoformat(end)) for start, end in saved)]


def kitchen_examples(root: Path, store: Store, *, holdout: Sequence[tuple[datetime, datetime]] = ()) -> tuple[np.ndarray, np.ndarray]:
    holdout = _windows(root, holdout)
    rows = sorted([(s["created_at"], np.asarray(s["embedding"], dtype=np.float32), s["label"]) for s in store.labeled_dish_samples()
                   if not any(start <= datetime.fromisoformat(s["created_at"]) <= end for start, end in holdout)], key=lambda row: row[0])
    if not rows:
        return np.zeros((0, 512), np.float32), np.zeros(0)
    return np.stack([row[1] for row in rows]), np.array([row[2] for row in rows], dtype=float)


def _adopt(path: Path, probe: dict | None, y: np.ndarray) -> dict:
    if probe is None:
        return {"adopted": False, "reason": f"Not enough labels yet: {int(y.sum())} dishes and {int(len(y) - y.sum())} mistakes; {MIN_EXAMPLES} of each are needed."}
    if probe["held_out"]["auc"] < MIN_AUC:
        return {"adopted": False, "reason": f"Held-out AUC {probe['held_out']['auc']} is below {MIN_AUC}.", "held_out": probe["held_out"]}
    probe["trained_at"] = stamp()
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(probe))
    os.replace(temporary, path)
    return {"adopted": True, "examples": probe["examples"], "held_out": probe["held_out"], "threshold": probe["threshold"]}


def refit(root: Path, store: Store, detect: Callable[[bytes], tuple[Any, list[dict]]], embed: Callable[[list[Any]], np.ndarray],
          *, holdout: Sequence[tuple[datetime, datetime]] = ()) -> dict:
    X, y = examples(root, store, detect, embed, holdout=holdout)
    return _adopt(Path(root) / "models" / PROBE_NAME, train(X, y), y)


def refit_kitchen(root: Path, store: Store, *, holdout: Sequence[tuple[datetime, datetime]] = ()) -> dict:
    X, y = kitchen_examples(root, store, holdout=holdout)
    return _adopt(Path(root) / "models" / KITCHEN_PROBE_NAME, train(X, y, l2=KITCHEN_L2), y)
