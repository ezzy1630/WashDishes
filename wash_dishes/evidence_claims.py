from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from .store import parse_stamp, utcnow

PROOF_KEEP = timedelta(days=7)
PROOF_LABELS = {
    'before': ('before', 'Before this change'),
    'putting': ('context', 'Person at the dish location'),
    'left': ('presence', 'Dish visible after this change'),
    'using1': ('use', 'Possible use of this dish'),
    'using2': ('use', 'Possible use of this dish'),
    'late': ('late', 'Matching dish visible after the deadline'),
}


def at_iso(at: str | float) -> str:
    return (parse_stamp(at) if isinstance(at, str) else datetime.fromtimestamp(at, timezone.utc)).isoformat(
        timespec='milliseconds')


def claim(dish_id, kind, label, at, source, **meta):
    observed = at_iso(at)
    footage_at = None
    if kind not in ('firsthand', 'visibility_gap'):
        footage_at = at_iso((parse_stamp(observed) - timedelta(seconds=5)).timestamp())
    return {'kind': kind, 'label': label, 'at': observed, 'dish_id': dish_id, 'source': source,
            'footage_at': footage_at, 'image_url': None, **meta}


def proof_panels(data):
    using = data.get('using_at') or []
    stages = ('before', 'using1', 'using2', 'late') if len(using) == 2 else ('before', 'putting', 'left', 'late')
    for key in stages:
        at = using[int(key[-1]) - 1] if key.startswith('using') else data.get(key + '_at')
        if at is not None:
            yield key, at, *PROOF_LABELS[key]


def personal_deadline(store, oid: int, last_use: float) -> float:
    with store.lock:
        row = store.conn.execute("""
            SELECT o.due_at, coalesce((SELECT max(e.created_at) FROM events e
                WHERE e.obligation_id=o.id AND e.event='start_timer'), o.created_at) AS timer_start
            FROM obligations o WHERE o.id=?
        """, (oid,)).fetchone()
    due, start = parse_stamp(row['due_at']).timestamp(), parse_stamp(row['timer_start']).timestamp()
    return max(due, last_use + (due - start))


def proof_records(store, ids):
    if not ids or not store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='proofs'").fetchone():
        return {}
    result = {}
    for row in store.conn.execute('SELECT * FROM proofs WHERE obligation_id IN (SELECT value FROM json_each(?))',
                                  (json.dumps(ids),)):
        data = json.loads(row['data'])
        result[str(row['obligation_id'])] = {'status': row['status'], 'created_at': row['created_at'],
            'data': {k: data[k] for k in ('reason', 'before_at', 'putting_at', 'left_at', 'using_at', 'late_at')
                     if k in data}}
    return result


def putdowns(store, ids, now=None):
    """Saved photos of someone setting a dish down. They never establish who used it."""
    if not ids or not store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='proofs'").fetchone():
        return {}
    result = {}
    for row in store.conn.execute("""
        SELECT obligation_id,data FROM proofs WHERE status IN ('review','vetoed')
            AND julianday(created_at)>julianday(?) AND obligation_id IN (SELECT value FROM json_each(?))
    """, (((now or utcnow()) - PROOF_KEEP).isoformat(), json.dumps(ids))):
        oid, data = row['obligation_id'], json.loads(row['data'])
        if (all(valid_camera_box(data.get(k)) for k in ('box', 'person_box'))
                and all(data.get(f'{k}_at') and proof_path(store.root, oid, k) for k in ('putting', 'late'))):
            result[oid] = data
    return result


def proof_path(root: Path, oid: int, key: str) -> Path | None:
    if key not in PROOF_LABELS:
        return None
    path = root / 'proofs' / str(oid) / (key + '.jpg')
    if not path.parent.is_symlink() and not path.is_symlink() and path.is_file():
        return path
    return None


def proof_claims(oid, proof):
    if not proof:
        return []
    if proof['status'] == 'ready':
        return [claim(oid, kind, label, at, 'proof', panel=key)
                for key, at, kind, label in proof_panels(proof['data'])]
    if reason := proof['data'].get('reason'):
        return [claim(oid, 'visibility_gap', 'Use and identity remain unverified', proof['created_at'], 'proof',
                      reason=reason)]
    return []


def valid_camera_box(box) -> bool:
    if not isinstance(box, list) or len(box) != 4 or not all(type(v) in (int, float) for v in box):
        return False
    x, y, w, height = box
    return 0 <= x < 1 and 0 <= y < 1 and w > 0 and height > 0 and x + w <= 1.001 and y + height <= 1.001


def snapshot_claim(oid, entry):
    if entry['kind'] != 'snapshot':
        return None
    label = entry['label']
    if label.startswith('Matching dish still visible after the deadline'):
        kind, label = 'late', PROOF_LABELS['late'][1]
    elif label in ('Dish left unattended', 'First observed here; deposit time unknown', 'Dish deposit'):
        kind, label = 'presence', 'Dish visible here'
    elif label == 'Before it was put down':
        kind, label = 'before', PROOF_LABELS['before'][1]
    elif label.startswith('Taken from '):
        kind = 'movement'
    elif label.startswith('Possible clean destination'):
        kind = 'movement'
    elif label in ('Person near this dish; handling is unverified', 'Nearby person; dish handling not localized'):
        kind, label = 'context', 'Person nearby. Handling unverified.'
    else:
        return None
    return claim(oid, kind, label, entry['created_at'], 'snapshot', evidence_id=entry['id'])


def strip_claims(oid, frames, source):
    for index, frame in enumerate(frames):
        if frame.get('at') is None:
            continue
        if source == 'dish_story' and index == 0:
            kind, label = 'before', PROOF_LABELS['before'][1]
        elif source == 'dish_story' and index == 3:
            kind, label = 'presence', 'Matching dish visible here'
        elif frame.get('person_boxes'):
            kind, label = 'context', 'Person nearby. Use unverified.'
        else:
            kind, label = 'context', 'Kitchen view'
        yield claim(oid, kind, label, frame['at'], source, panel_index=index)


def dish_claims(item, evidence, proof):
    oid = item['id']
    result = proof_claims(oid, proof)
    latest = {}
    for entry in evidence:
        if entry['label'] == 'dish story' and entry['kind'] == 'filmstrip':
            capture = json.loads(entry['capture']) if isinstance(entry['capture'], str) else entry['capture']
            latest['story'] = list(strip_claims(oid, (capture or {}).get('frames', []), 'dish_story'))
        elif observation := snapshot_claim(oid, entry):
            latest[observation['kind']] = [observation]
    result.extend(observation for observations in latest.values() for observation in observations)
    if item.get('named_at') and item.get('named_basis') == 'firsthand':
        result.append(claim(oid, 'firsthand', 'Housemate reported firsthand knowledge', item['named_at'], 'resident'))
    return sorted(result, key=lambda c: c['at'])


def proof_retained(proof, now=None):
    now = now or utcnow()
    return proof and proof['status'] == 'ready' and now < parse_stamp(proof['created_at']) + PROOF_KEEP


def answerability(claims):
    kinds = {c['kind'] for c in claims if c['image_url']}
    if {'use', 'late'} <= kinds:
        return 3
    if 'use' in kinds:
        return 2
    if 'late' in kinds:
        return 1
    return 0


def operator_proof_url(observation):
    return (f"/api/league/proof-media/{observation['dish_id']}/{observation['panel']}"
            f"?at={quote(observation['at'], safe='')}")
