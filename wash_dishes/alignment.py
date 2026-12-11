from __future__ import annotations

from collections import deque
from pathlib import Path

MAX_SHIFT = 0.10
MIN_RESPONSE = 0.05
TRUSTED_RESPONSE = 0.15
STABLE_READINGS = 5
AGREEMENT = 0.006
MIN_CHANGE = 0.004
ANCHOR_SECONDS = 300
REANCHOR_SECONDS = 600
CONFIRM_RESPONSE = 0.10
CONFIRM_DISTANCE = 0.02
UNMATCHED_SECONDS = 12 * 3600
WIDTH = 480


class ViewAlignment:

    def __init__(self, path: Path):
        self.path = Path(path)
        self.anchor_path = self.path.with_name(self.path.stem + "-anchor.npz")
        self.reference = None
        self.anchor = None
        self.anchor_offset: tuple[float, float] = (0.0, 0.0)
        self.anchor_at: float | None = None
        self.offset: tuple[float, float] = (0.0, 0.0)
        self.locked = False
        self.state = "unknown"
        self.response: float | None = None
        self.readings: deque[tuple[float, float]] = deque(maxlen=STABLE_READINGS)
        self.last_reading: tuple[float, float] | None = None
        self.unreadable_since: float | None = None
        self.reanchors = 0
        self.confirmed_at: float | None = None
        self.unmatched = False
        if self.path.exists():
            import numpy as np
            try:
                self.reference = np.load(self.path)
            except (OSError, ValueError):
                self.reference = None
            if self.reference is not None and self.anchor_path.exists():
                try:
                    saved = np.load(self.anchor_path)
                    self.anchor, self.anchor_offset = saved["features"], (float(saved["offset"][0]), float(saved["offset"][1]))
                    self.offset = self.anchor_offset
                    self.locked, self.state = True, "aligned"
                    if "confirmed_at" in saved.files and np.isfinite(saved["confirmed_at"]):
                        self.confirmed_at = float(saved["confirmed_at"])
                except (OSError, ValueError, KeyError):
                    self.anchor = None

    @property
    def has_reference(self) -> bool:
        return self.reference is not None

    @staticmethod
    def features(jpeg: bytes):
        import cv2
        import numpy as np
        image = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            return None
        image = cv2.resize(image, (WIDTH, round(WIDTH * image.shape[0] / image.shape[1])), interpolation=cv2.INTER_AREA)
        # The burned-in clock in the top-left changes every second; blank that corner.
        image[: image.shape[0] // 14, : image.shape[1] // 2] = 0
        image = cv2.GaussianBlur(image, (5, 5), 0).astype(np.float32)
        magnitude = cv2.magnitude(cv2.Sobel(image, cv2.CV_32F, 1, 0), cv2.Sobel(image, cv2.CV_32F, 0, 1))
        return np.log1p(magnitude)

    def _save(self, path: Path, write) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name("." + path.name + ".tmp")
        with open(temporary, "wb") as handle:
            write(handle)
        temporary.chmod(0o600)
        temporary.replace(path)

    def set_reference(self, jpeg: bytes) -> bool:
        import numpy as np
        features = self.features(jpeg)
        if features is None:
            return False
        self._save(self.path, lambda handle: np.save(handle, features))
        self.reference = features
        self.offset, self.locked, self.state = (0.0, 0.0), True, "aligned"
        self.readings.clear()
        self.last_reading = None
        self.unreadable_since = None
        self.confirmed_at, self.unmatched = None, False
        self._set_anchor(features, None)
        return True

    def _set_anchor(self, features, now: float | None) -> None:
        import numpy as np
        offset, confirmed = self.offset, np.nan if self.confirmed_at is None else self.confirmed_at
        try:
            self._save(self.anchor_path, lambda handle: np.savez(handle, features=features, offset=np.array(offset), confirmed_at=np.array(confirmed)))
        except OSError:
            pass
        self.anchor, self.anchor_offset, self.anchor_at = features, offset, now

    @staticmethod
    def _shift(reference, current) -> tuple[float, float, float] | None:
        import cv2
        if reference is None or current is None or current.shape != reference.shape:
            return None
        window = cv2.createHanningWindow(current.shape[::-1], cv2.CV_32F)
        # OpenCV applies the window in place when both dimensions already fit
        # its Fourier transform. Both pictures may be reused as anchors.
        (sx, sy), response = cv2.phaseCorrelate(reference.copy(), current.copy(), window)
        return sx / current.shape[1], sy / current.shape[0], float(response)

    def _from_anchor(self, current) -> tuple[float, float, float] | None:
        relative = self._shift(self.anchor, current)
        if relative is None or relative[2] < MIN_RESPONSE:
            return None
        return self.anchor_offset[0] + relative[0], self.anchor_offset[1] + relative[1], relative[2]

    def measure(self, jpeg: bytes, current=None) -> tuple[float, float, float] | None:
        current = self.features(jpeg) if current is None else current
        reading = self._shift(self.reference, current)
        if reading is None or reading[2] >= MIN_RESPONSE:
            return reading
        return self._from_anchor(current) or reading

    def observe(self, jpeg: bytes, *, now: float, people: int = 0) -> tuple[float, float] | None:
        if people:
            return None
        current = self.features(jpeg)
        reading = self._shift(self.reference, current)
        if reading is None:
            return None
        self._check_match(reading, now)
        trusted = reading[2] >= TRUSTED_RESPONSE
        if reading[2] < MIN_RESPONSE:
            reading = self._from_anchor(current) or reading
        dx, dy, self.response = reading
        if self.response < MIN_RESPONSE:
            self.last_reading = None
            self.unreadable_since = self.unreadable_since or now
            if now - self.unreadable_since >= REANCHOR_SECONDS:
                self._set_anchor(current, now)
                self.locked = True
                if self.state != "moved":
                    self.state = "aligned"
                self.readings.clear()
                self.last_reading, self.unreadable_since = None, None
                self.reanchors += 1
            return None
        self.unreadable_since = None
        self.last_reading = (dx, dy)
        if not trusted:
            return None
        self.readings.append((dx, dy))
        if len(self.readings) < STABLE_READINGS:
            return None
        xs, ys = sorted(r[0] for r in self.readings), sorted(r[1] for r in self.readings)
        if xs[-1] - xs[0] > AGREEMENT or ys[-1] - ys[0] > AGREEMENT:
            return None
        target = (xs[len(xs) // 2], ys[len(ys) // 2])
        if max(abs(target[0]), abs(target[1])) > MAX_SHIFT:
            self.state = "moved"
            return None
        self.state, self.unmatched = "aligned", False
        if not self.locked:
            self.offset, self.locked = target, True
            self._set_anchor(current, now)
            return None
        change = (target[0] - self.offset[0], target[1] - self.offset[1])
        if max(abs(change[0]), abs(change[1])) < MIN_CHANGE:
            if self.anchor_at is None or now - self.anchor_at >= ANCHOR_SECONDS:
                self._set_anchor(current, now)
            return None
        self.offset = target
        self._set_anchor(current, now)
        return change

    def _check_match(self, reading: tuple[float, float, float], now: float) -> None:
        dx, dy, response = reading
        if response >= CONFIRM_RESPONSE and max(abs(dx - self.offset[0]), abs(dy - self.offset[1])) <= CONFIRM_DISTANCE:
            self.confirmed_at = now
            if self.unmatched:
                self.unmatched, self.state = False, "aligned"
        elif self.confirmed_at is None:
            self.confirmed_at = now
        elif not self.unmatched and now - self.confirmed_at >= UNMATCHED_SECONDS:
            self.unmatched, self.state = True, "moved"

    @property
    def settled(self) -> bool:
        if self.reference is None:
            return True
        if not self.locked or self.state == "moved":
            return False
        if self.last_reading is None:
            return True
        return max(abs(self.last_reading[0] - self.offset[0]), abs(self.last_reading[1] - self.offset[1])) <= 2 * AGREEMENT

    def status(self) -> dict:
        return {"state": self.state if self.reference is not None else "unknown", "settled": self.settled, "offset": [round(self.offset[0], 4), round(self.offset[1], 4)],
                "response": None if self.response is None else round(self.response, 3), "has_reference": self.reference is not None,
                "unmatched": self.unmatched}


def shift_box(box: list[float], dx: float, dy: float) -> list[float]:
    x, y, w, h = box
    return [min(max(0.0, x + dx), 1 - w), min(max(0.0, y + dy), 1 - h), w, h]


def shift_areas(areas: list[dict], offset: tuple[float, float]) -> list[dict]:
    if offset == (0.0, 0.0):
        return areas
    dx, dy = offset
    return [{**area, "box": shift_box(area["box"], dx, dy),
             **({"outline": [[x + dx, y + dy] for x, y in area["outline"]]} if "outline" in area else {})} for area in areas]
