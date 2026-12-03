"""Three-frame kitchen interaction encoder with per-frame object and person coordinates."""
import math

import numpy as np
from PIL import Image, ImageDraw

MEAN = np.float32([.485, .456, .406])[:, None, None]
STD = np.float32([.229, .224, .225])[:, None, None]


def inputs(image, item, actor):
    width, height = image.size

    def rect(box):
        x, y, w, h = box
        return int(width*x), int(height*y), int(width*(x+w)), int(height*(y+h))

    def padded(b, fraction):
        x, y, right, bottom = b
        dw, dh = (right-x)*fraction, (bottom-y)*fraction
        return max(0, int(x-dw)), max(0, int(y-dh)), min(width, int(right+dw)+1), min(height, int(bottom+dh)+1)

    person, dish = rect(actor), rect(item)
    marked = image.copy()
    drawing = ImageDraw.Draw(marked)
    drawing.rectangle(person, outline=(0, 200, 255), width=2)
    drawing.rectangle(dish, outline=(255, 195, 20), width=2)
    area = (min(dish[0], person[0]), min(dish[1], person[1]), max(dish[2], person[2]), max(dish[3], person[3]))
    crops = [marked.crop(padded(area, .08)), image.crop(padded(dish, .25))]
    rgb = np.stack([np.asarray(c.resize((224, 160), Image.Resampling.BILINEAR), dtype=np.float32) for c in crops])
    return (rgb.transpose(0, 3, 1, 2) / 255 - MEAN) / STD


class Scorer:
    def __init__(self, model, head):
        import cv2

        cv2.setNumThreads(1)
        self.net = cv2.dnn.readNetFromONNX(str(model))
        with np.load(head, allow_pickle=False) as coefficients:
            self.weight = coefficients['weight']
            self.bias = coefficients['bias'].item()
        if self.weight.shape != (3456,) or not np.isfinite(self.weight).all() or not math.isfinite(self.bias):
            raise ValueError('Expected finite weights for the three-frame use model.')

    def score(self, photos, center, dish, actor):
        return self.track_score(photos, center, [dish] * len(photos), [actor] * len(photos))

    def track_score(self, photos, center, dishes, actors):
        batch = np.concatenate([inputs(frame, dish, actor) for frame, dish, actor in zip(photos, dishes, actors, strict=True)])
        self.net.setInput(batch)
        views = self.net.forward().reshape(3, 1152)
        feature = np.concatenate([views[center], views.mean(0), np.abs(np.diff(views, axis=0)).mean(0)])
        logit = float(feature @ self.weight + self.bias)
        if not math.isfinite(logit):
            raise ValueError('The use model produced an invalid score.')
        return 1 / (1 + math.exp(-max(-100, min(logit, 100))))
