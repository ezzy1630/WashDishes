from __future__ import annotations

import json
import math
from collections.abc import Sequence
from functools import lru_cache

SIMILARITY_THRESHOLD = 0.940846
MAX_EXEMPLARS = 64
EMBEDDING_SIZE = 512


def unit_embedding(values: Sequence[float]) -> list[float]:
    if len(values) != EMBEDDING_SIZE or any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
        raise ValueError('Expected finite CLIP ViT-B/32 features.')
    length = math.sqrt(sum(v * v for v in values))
    if length == 0:
        raise ValueError('Expected nonzero CLIP features.')
    return [v / length for v in values]


@lru_cache(maxsize=256)
def saved_embedding(value: str) -> tuple[float, ...]:
    return tuple(unit_embedding(json.loads(value)))


def similarity(left: Sequence[float], right: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(left, right))
