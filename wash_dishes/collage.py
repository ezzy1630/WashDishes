"""The proof picture sent to the house group chat: four photos of one dish, marked, with times.

Kept apart from proofs.py so the picture's design can change without touching how proofs are found.
It is read as a small image in a chat thread, so text is large, captions are short, and the photos
are cropped close enough that the dish is easy to find.
"""
from __future__ import annotations

import re
from datetime import datetime
from datetime import timezone as utc
from functools import cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .evidence_claims import proof_panels
from .notify import timezone
from .store import Store
from .vision import COOKWARE_LABELS

STAGES = ("before", "putting", "left", "late")
# Part of every cached picture's name, so a new design is never hidden behind an old cached copy.
VERSION = 6

WIDTH, MARGIN, GAP = 1080, 40, 24
PANEL_W = (WIDTH - 2 * MARGIN - GAP) // 2
PANEL_H = PANEL_W * 3 // 4
CAPTION_H = 92
PAPER, INK, MUTED, DISH, SHADE = "#111316", "#e8eaed", "#a3aab2", "#ffe04f", "#000000"
MIN_MARK = 64          # px; a cup across the room still gets a mark you can see on a phone
MIN_CROP = 0.36        # of the frame width, so the spot stays recognisable
# The camera's own clock and "tapo" logo (x, y, w, h of the frame). Each panel already says when it
# was taken, so the crop leaves these out whenever the dish and the person still fit.
CAMERA_MARKS = ((0.0, 0.0, 0.41, 0.05), (0.0, 0.89, 0.12, 0.10))
MONA = Path(__file__).parent / "static" / "fonts" / "MonaSans.woff2"


@cache
def _type(size: int, weight: int = 450) -> ImageFont.FreeTypeFont:
    """Mona Sans like the dashboard; the system sans where this Pillow cannot read WOFF2."""
    from .evidence_image import font
    return font(size, weight >= 600)


def _clock(at: float) -> str:
    return datetime.fromtimestamp(at, utc.utc).astimezone(timezone()).strftime("%-I:%M %p")


def _later(seconds: float) -> str:
    hours, minutes = int(seconds // 3600), int(seconds // 60)
    return f"{hours} hour{'s' * (hours != 1)} later" if hours else f"{minutes} min later"


# The dish check's words for the detector's cup, pot and pan.
SAME_KIND = {"mug": "cup", "drinking glass": "cup", **COOKWARE_LABELS}


def dish_name(dishes: list[dict], looks_like: str | None = None) -> str:
    """"pan" for one pan, "2 cups, bowl" for several. One dish is named only if the dish check's
    second look agrees with the detector: in the sink the detector calls pans and lids "bowl", and a
    wrong word undermines the whole picture, so a disagreement just says "dish"."""
    if len(dishes) == 1 and dishes[0]["quantity"] == 1:
        kind = dishes[0]["kind"]
        return kind if looks_like is None or SAME_KIND.get(looks_like, looks_like) == kind else "dish"
    return Store.dish_description(dishes)


def place(location: str | None) -> str:
    # Area names carry setup notes such as "(visible portion)" that mean nothing in a chat.
    return re.sub(r"\s*\([^)]*\)", "", location or "").strip() or "Kitchen"


def _fit(draw: ImageDraw.ImageDraw, text: str, sizes: range, weight: int, width: int) -> tuple[str, ImageFont.FreeTypeFont]:
    """The largest size that fits on one line; at the smallest, the end is cut with an ellipsis."""
    for size in sizes:
        font = _type(size, weight)
        if draw.textlength(text, font=font) <= width:
            return text, font
    while len(text) > 1 and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text.rstrip() + "…", font


def _crop(dish: list[list[float]], person: list[float] | None, aspect: float) -> tuple[float, float, float, float]:
    """One region for every panel: the dish, plus the head and shoulders of whoever put it down.

    Legs are left out on purpose; including the whole body shrinks the dish to a speck. When the
    person is too far away to fit as well, the dish wins."""
    boxes = list(dish)
    if person:
        x, y, w, h = person
        boxes.append([x, y, w, min(h, max(w, h * 0.4))])
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[0] + b[2] for b in boxes), max(b[1] + b[3] for b in boxes)
    w = min(1.0, max(MIN_CROP, (x1 - x0) * 1.3, (y1 - y0) * 1.3 * aspect))
    h = min(1.0, w / aspect)
    w = h * aspect
    left, top = (x0 + x1) / 2 - w / 2, (y0 + y1) / 2 - h / 2
    dx0, dy0 = min(b[0] for b in dish), min(b[1] for b in dish)
    dx1, dy1 = max(b[0] + b[2] for b in dish), max(b[1] + b[3] for b in dish)
    left = max(min(left, dx0 - 0.02), dx1 + 0.02 - w)
    top = max(min(top, dy0 - 0.02), dy1 + 0.02 - h)
    left, top = min(max(left, 0.0), 1 - w), min(max(top, 0.0), 1 - h)
    return _clear_of_marks(left, top, w, h, boxes)


def _clear_of_marks(left: float, top: float, w: float, h: float, boxes: list[list[float]]) -> tuple[float, float, float, float]:
    """Slide the region the least distance that leaves out the camera's clock and logo, keeping
    everything it showed of the dish and the person; if no slide does, the marks stay in."""
    def shows(x0, y0, box):
        return x0 <= box[0] and y0 <= box[1] and box[0] + box[2] <= x0 + w and box[1] + box[3] <= y0 + h

    def marked(x0, y0):
        return any(x0 < x + mw and x < x0 + w and y0 < y + mh and y < y0 + h for x, y, mw, mh in CAMERA_MARKS)

    kept = [box for box in boxes if shows(left, top, box)]
    moves = [(0.0, 0.0)] + [move for x, y, mw, mh in CAMERA_MARKS
                            for move in ((x + mw - left, 0.0), (x - left - w, 0.0), (0.0, y + mh - top), (0.0, y - top - h))]
    for dx, dy in sorted(moves, key=lambda m: abs(m[0]) + abs(m[1])):
        x0, y0 = left + dx, top + dy
        if (-1e-9 <= x0 <= 1 - w + 1e-9 and -1e-9 <= y0 <= 1 - h + 1e-9 and not marked(x0, y0)
                and all(shows(x0, y0, box) for box in kept)):
            return x0, y0, x0 + w, y0 + h
    return left, top, left + w, top + h


def _mark(draw: ImageDraw.ImageDraw, rect: tuple[float, float, float, float], style: str) -> None:
    """solid: the dish. dashed: where it will be. corners: the spot, without covering whoever is there."""
    x0, y0, x1, y1 = rect
    for color, width in ((SHADE, 11), (DISH, 6)):
        if style == "solid":
            draw.rounded_rectangle(rect, radius=10, outline=color, width=width)
        elif style == "corners":
            arm = min(x1 - x0, y1 - y0) * 0.32 + 6
            for cx, cy, dx, dy in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
                draw.line([(cx, cy + dy * arm), (cx, cy), (cx + dx * arm, cy)], fill=color, width=width, joint="curve")
        else:
            for a, b in (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))):
                length = max(abs(b[0] - a[0]), abs(b[1] - a[1]))
                steps = max(3, round(length / 13)) | 1  # odd, so every side starts and ends on a dash
                for i in range(0, steps, 2):
                    s, e = i / steps, min(1.0, (i + 1) / steps)
                    draw.line([(a[0] + (b[0] - a[0]) * s, a[1] + (b[1] - a[1]) * s),
                               (a[0] + (b[0] - a[0]) * e, a[1] + (b[1] - a[1]) * e)], fill=color, width=width)


def render(meta: dict, pictures: dict[str, bytes], name: str | None) -> bytes:
    from . import evidence_image as visual
    day = datetime.fromtimestamp(meta['putting_at'],utc.utc).astimezone(timezone())
    using_dishes = meta.get('using_dish_boxes') or [meta['box'], meta['box']]
    boxes = [meta['box'], meta.get('before_box') or meta['box'], *using_dishes,
             *([meta['late_box']] if meta.get('late_box') else [])]
    panels = []
    # The same panels and labels are used in the operator and house claim records.
    bounds = visual.region(boxes, pictures.get('left') or pictures['before'])
    for key, at, _, label in proof_panels(meta):
        if key not in pictures:
            continue
        box = meta.get(f'{key}_box') or meta['box']
        people = meta.get('person_box') if key == 'putting' else None
        if key.startswith('using'):
            people = meta['using_boxes'][int(key[-1]) - 1]
        if people:
            x,y,w,h = people
            box = [x,y,w,min(h,max(w,h*.6))]
        if key.startswith('using'):
            # Both outlined: the dish (yellow) and the person using it.
            panels.append({'jpeg':pictures[key],'label':label,'time':_clock(at),
                           'boxes':[using_dishes[int(key[-1]) - 1]],'person_boxes':[box],'people':True})
            continue
        panels.append({'jpeg':pictures[key],'label':label,'time':_clock(at),
                       'boxes':[box],'people':bool(people),'expected':key == 'before' and 'before_box' not in meta,
                       **({} if people else {'region':bounds})})
    title = f"{name} · {meta['dish']}" if name else meta['dish'].capitalize()
    return visual.render(title,f"{day:%b %-d} · {place(meta['location'])}",panels,
                         ['Only name someone if you know they left these dishes'])


def render_resident(meta: dict, pictures: dict[str, bytes], *, pair: bool) -> bytes:
    """Render use and lateness in two photos, or the full four-photo timeline."""
    from . import evidence_image as visual

    times = dict(before=meta['before_at'], using1=meta['using_at'][0],
                 using2=meta['using_at'][1], late=meta['late_at'])
    labels = {'before': 'Before', 'using1': 'In use', 'using2': 'In use', 'late': 'Still there'}
    stages = ('using1', 'late') if pair else ('before', 'using1', 'using2', 'late')
    title_height = 144
    row_height = PANEL_H + CAPTION_H + GAP
    canvas = Image.new('RGB', (WIDTH, MARGIN + title_height + row_height * (len(stages) // 2)), PAPER)
    draw = ImageDraw.Draw(canvas)
    day = datetime.fromtimestamp(times['using1'], utc.utc).astimezone(timezone())
    title, font = _fit(draw, meta['dish'].capitalize(), range(68, 47, -2), 600, WIDTH - 2 * MARGIN)
    draw.text((MARGIN, 24), title, font=font, fill=INK)
    caption = f"{day:%b %-d} · {place(meta['location'])}"
    if meta.get('resident_name'):
        caption += f" · Household attribution: {meta['resident_name']}"
    subtitle, font = _fit(draw, caption, range(38, 27, -2), 450,
                          WIDTH - 2 * MARGIN)
    draw.text((MARGIN, 104), subtitle, font=font, fill=MUTED)
    for i, key in enumerate(stages):
        picture = pictures[key]
        box = meta.get(f'{key}_box') or meta['box']
        context = [box]
        if key.startswith('using'):
            frame = int(key[-1]) - 1
            box = (meta.get('using_dish_boxes') or [box, box])[frame]
            x, y, w, height = box
            dx, dy = max(w, 0.08), max(height, 0.09)
            left, top = max(0, x - dx), max(0, y - dy)
            right, bottom = min(1, x + w + dx), min(1, y + height + dy / 2)
            context = [[left, top, right - left, bottom - top]]
            if frame == 0 and (person := (meta.get('using_boxes') or [None])[0]):
                # Keep the head and upper body in the wide shot. The second
                # use photo in the full collage concentrates on the action.
                x, y, w, height = person
                context.append([x, y, w, min(height, max(w, height * 0.55))])
        bounds = visual.region(context, picture, display_aspect=PANEL_W / PANEL_H)
        image = ImageOps.contain(visual.crop(picture, bounds), (PANEL_W, PANEL_H), Image.Resampling.LANCZOS)
        left = MARGIN + (i % 2) * (PANEL_W + GAP)
        top = MARGIN + title_height + (i // 2) * row_height
        px, py = left + (PANEL_W - image.width) // 2, top + (PANEL_H - image.height) // 2
        canvas.paste(image, (px, py))
        x0, y0, x1, y1 = bounds
        x, y, w, height = box
        sx, sy = image.width / (x1 - x0), image.height / (y1 - y0)
        rect = (px + (x - x0) * sx, py + (y - y0) * sy,
                px + (x + w - x0) * sx, py + (y + height - y0) * sy)
        expected = key == 'before' and 'before_box' not in meta
        _mark(draw, rect, 'dashed' if expected else 'corners' if key.startswith('using') else 'solid')
        draw.text((left, top + PANEL_H + 6), labels[key], font=_type(41, 600), fill=INK)
        clock = datetime.fromtimestamp(times[key], utc.utc).astimezone(timezone()).strftime('%-I:%M:%S %p')
        draw.text((left, top + PANEL_H + 54), clock, font=_type(34), fill=MUTED)
    return visual.jpeg(canvas)


def render_out(meta: dict, picture: bytes, name: str | None) -> bytes:
    from . import evidence_image as visual
    when = datetime.fromtimestamp(meta['out_since'],utc.utc).astimezone(timezone())
    note = f"Arrival wasn't recorded — it was already here at {when:%-I:%M %p}."
    return visual.render('Dishes to check',place(meta['location']),
                         [{'jpeg':picture,'label':'Seen again · '+_later(max(0,meta['photo_at']-meta['out_since'])),
                           'time':_clock(meta['photo_at']),'boxes':[meta['box']]}],
                         [note,'Only name someone if you know they left these dishes'])
