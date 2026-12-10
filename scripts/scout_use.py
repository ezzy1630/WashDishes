"""Find candidate use moments before a dish is left anywhere, using only retained camera data.

Run python -m scripts.scout_use --help. Results are private training and review inputs.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from PIL import Image

from wash_dishes.putdown import _reach, decoded_photos
from wash_dishes.recordings import retained_segments
from wash_dishes.use_encoder import Scorer


def neighbors(frames, at):
    """Three different source pictures in one recorder file. The marked photo can be at an edge."""
    if not frames:
        return None
    targets, center = [at - 1.5, at, at + 1.5], 1
    if at - frames[0][0] < 1.5:
        targets, center = [at, at+1.5, at+3], 0
    elif frames[-1][0] - at < 1.5:
        targets, center = [at-3, at-1.5, at], 2
    views = [min(frames, key=lambda f: abs(f[0]-t)) for t in targets]
    if any(abs(v[0]-t) > .35 for v, t in zip(views, targets)) or len({v[0] for v in views}) != 3:
        return None
    if len({v[1] for v in views}) != 3:
        return None
    return views, center


def proposals(detections):
    people = [d for d in detections if d['kind'] == 'person' and d['score'] >= .3]
    for d in detections:
        if d['kind'] == 'person' or d['score'] < .3:
            continue
        near = [p for p in people if _reach(d['box'], p['box']) <= .02]
        if len(near) == 1:
            yield d, near[0]


def scan(root, start, end, output, model, head, every):
    if output.exists():
        raise FileExistsError(f'Choose a new output directory: {output}')
    output.parent.mkdir(exist_ok=True, parents=True)
    scorer = Scorer(model, head)
    summary = dict(scored=0, high=0, journal_rows=0, unaligned=0, segments_with_candidates=0, decode_failures=[])
    last = -math.inf
    uri = (root / 'journal.db').resolve().as_uri() + '?mode=ro'
    with tempfile.TemporaryDirectory(dir=output.parent) as work, closing(sqlite3.connect(uri, uri=True)) as db:
        packet = Path(work) / 'packet'
        packet.mkdir(mode=0o700)
        photos = packet / 'photos'
        photos.mkdir(mode=0o700)
        with (packet / 'scores.jsonl').open('w') as stream:
            for lo, hi, file in retained_segments(root / 'buffer'):
                if hi < start or lo > end:
                    continue
                pending = []
                for at, encoded in db.execute('SELECT at,detections FROM frames WHERE at>=? AND at<? ORDER BY at',
                                              (max(lo, start), min(hi, end))):
                    summary['journal_rows'] += 1
                    if at - last < every:
                        continue
                    pairs = list(proposals(json.loads(encoded)))
                    if pairs:
                        pending.append((at, pairs))
                        last = at
                if not pending:
                    continue
                summary['segments_with_candidates'] += 1
                try:
                    frames = decoded_photos((lo, hi, file), fps=2, deadline=time.monotonic()+30)
                except (OSError, RuntimeError, TimeoutError) as error:
                    summary['decode_failures'].append({'segment': file.name, 'reason': str(error)})
                    continue
                if not frames:
                    summary['decode_failures'].append({'segment': file.name, 'reason': 'no source pictures'})
                cache = {}
                for at, pairs in pending:
                    chosen = neighbors(frames, at)
                    if chosen is None:
                        summary['unaligned'] += len(pairs)
                        continue
                    views, center = chosen
                    for t, jpeg in views:
                        if t not in cache:
                            with Image.open(io.BytesIO(jpeg)) as im:
                                image = im.convert('RGB')
                            image.thumbnail((864, 486), Image.Resampling.BILINEAR)
                            cache[t] = image
                    for dish, person in pairs:
                        score = scorer.score([cache[t] for t, _ in views], center, dish['box'], person['box'])
                        record = {'source': file.name, 'journal_at': at, 'marked_index': center, 'kind': dish['kind'],
                                  'dish_box': dish['box'], 'person_box': person['box'], 'score': score,
                                  'source_offsets': [round(t-lo, 4) for t, _ in views], 'at': views[center][0]}
                        summary['scored'] += 1
                        if score >= .90:
                            summary['high'] += 1
                            record['photos'] = []
                            for _, jpeg in views:
                                name = hashlib.sha256(jpeg).hexdigest()+'.jpg'
                                target = photos / name
                                if not target.exists():
                                    target.write_bytes(jpeg)
                                record['photos'].append(name)
                        stream.write(json.dumps(record, separators=(',', ':'))+'\n')
        summary.update(start=start, end=end, sample_interval=every, score_threshold=.90,
                       model_sha256=hashlib.sha256(model.read_bytes()).hexdigest(),
                       head_sha256=hashlib.sha256(head.read_bytes()).hexdigest())
        (packet / 'summary.json').write_text(json.dumps(summary, indent=2)+'\n')
        if output.exists():
            raise FileExistsError(output)
        os.rename(packet, output)
    return summary


def camera_time(value):
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise argparse.ArgumentTypeError('Include the camera time zone offset.')
    return at.timestamp()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--data', type=Path, required=True, help='Replay root with journal.db and buffer/')
    p.add_argument('--model', type=Path, required=True, help='Six-crop MobileNet ONNX feature encoder')
    p.add_argument('--head', type=Path, required=True, help='Three-frame use head in NPZ format')
    p.add_argument('--start', type=camera_time, required=True)
    p.add_argument('--end', type=camera_time, required=True)
    p.add_argument('--out', type=Path, required=True, help='New private output folder')
    p.add_argument('--every', type=float, default=1.0, help='Minimum seconds between journal candidates')
    args = p.parse_args()
    if args.end <= args.start or not math.isfinite(args.every) or args.every <= 0:
        p.error('Provide an increasing time window and positive sample interval.')
    print(json.dumps(scan(args.data, args.start, args.end, args.out, args.model, args.head, args.every), indent=2))


if __name__ == '__main__':
    main()
