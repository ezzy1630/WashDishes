"""A second opinion from Gemini on one question: was this dish already there in the earlier picture?

Off unless a key is saved in <data>/gemini-key or GEMINI_API_KEY. If Gemini cannot be reached, the
Jetson's own checks decide alone, as they do without a key.
"""
from __future__ import annotations

import base64
import json
import os
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
MODEL = "gemini-decision-1"
TIMEOUT_SECONDS = 20
SIDE = 640  # pixels: enough to see a fork without sending the whole kitchen
QUESTION = {
    "type": "noul",
    "instructions": "Is the dish marked by the red rectangle in the second picture already sitting in that "
                    "same place in the first picture?",
    "criteria": {
        "true_description": "The same dish sits in the red rectangle in both pictures. The light may differ, "
                            "or something may have been put in it, on it or in front of it.",
        "false_description": "In the first picture the red rectangle holds bare surface, or a different object.",
    },
}


def load_key(root: Path) -> str | None:
    path = Path(root) / "gemini-key"
    saved = path.read_text().strip() if path.is_file() else ""
    return os.getenv("GEMINI_API_KEY", saved) or None


def outlined(jpeg: bytes, box: list[float]) -> bytes:
    """The spot and its surroundings, with the dish's place marked."""
    import cv2
    import numpy as np

    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("could not read a picture")
    height, width = image.shape[:2]
    x, y, w, h = box[0] * width, box[1] * height, box[2] * width, box[3] * height
    reach = 1.3 * max(w, h, width * .04)
    left, top = int(max(0, x + w / 2 - reach)), int(max(0, y + h / 2 - reach))
    view = image[top:int(y + h / 2 + reach), left:int(x + w / 2 + reach)]
    scale = SIDE / max(view.shape[:2])
    view = cv2.resize(view, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
    corners = [(int((px - left) * scale), int((py - top) * scale)) for px, py in ((x, y), (x + w, y + h))]
    cv2.rectangle(view, *corners, (0, 0, 255), 3)
    return cv2.imencode(".jpg", view, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()


def already_there(key: str, before: bytes, after: bytes, box: list[float]) -> float | None:
    """How likely it is that the dish in `after` was already there in `before`; None if Gemini did not answer."""
    pictures = [{"type": "image", "data": base64.b64encode(outlined(jpeg, box)).decode(), "mime_type": "image/jpeg",
                 "resolution": "high"} for jpeg in (before, after)]
    body = {"model": MODEL, "questions": {"already_there": QUESTION}, "input": [
        {"type": "text", "text": "Two pictures from one fixed camera, the first taken before the second."}, *pictures]}
    request = Request(URL, json.dumps(body).encode(), {"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            answer = json.load(response)["answers"]["already_there"]["noul"]
    except (URLError, HTTPException, OSError, ValueError, KeyError, TypeError):
        return None
    return float(answer) if isinstance(answer, (int, float)) else None


def checker(root: Path) -> Callable[[bytes, bytes, list[float]], float | None] | None:
    key = load_key(root)
    return (lambda before, after, box: already_there(key, before, after, box)) if key else None
