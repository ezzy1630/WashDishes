"""One-tap house naming from reviewed use frames and local appearance cues."""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import evidence_claims, house_visits
from .identity_fit import DISPLAY_THRESHOLDS, _write, summary
from .store import AUTO_MIN_ACCURACY, IDENTITY_WEIGHTS_FILE, parse_stamp, stamp, utcnow

REPORT = 'house-naming-calibration.json'
POLICY = 1
OFFER = 'house_naming_suggestion'
ANSWER = 'house_naming_suggestion_answer'
LOOKBACK = timedelta(days=14)
log = logging.getLogger(__name__)


def reviewed_use(store, oid: int, data: dict, due_at: str | None) -> bool:
    review = data.get('review')
    if not isinstance(review, dict) or review.get('passed') is not True:
        return False
    scores = review.get('scores')
    linked = scores.get('linked') if isinstance(scores, dict) else None
    if type(linked) is not int or linked < 2:
        return False
    using = data.get('using_at')
    if not due_at or not isinstance(using, list) or len(using) != 2 or not evidence_claims.valid_camera_box(data.get('late_box')):
        return False
    times = [data.get('before_at'), *using, data.get('late_at')]
    return (all(type(at) in (int, float) and math.isfinite(at) for at in times)
            and all(a < b for a, b in zip(times, times[1:]))
            and times[-1] >= evidence_claims.personal_deadline(store, oid, using[-1]))


def proof_rows(store, ids):
    if not ids or not store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='proofs'").fetchone():
        return {}
    return {row['obligation_id']: dict(row) | {'data': json.loads(row['data'])} for row in store.conn.execute("""
        SELECT p.*, o.due_at FROM proofs p JOIN obligations o ON o.id=p.obligation_id
        WHERE p.status='ready' AND json_type(p.data,'$.review.passed')='true'
        AND p.obligation_id IN (SELECT value FROM json_each(?))""", (json.dumps(ids),))}


def collect_use_cues(store):
    """Describe the people selected by proof review in the existing identity job."""
    from .vision import LocalVision

    with store.lock:
        if not store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='proofs'").fetchone():
            return
        ids = [r[0] for r in store.conn.execute("""
            SELECT obligation_id FROM proofs WHERE status='ready'
            AND json_type(data,'$.review.passed')='true' AND json_type(data,'$.use_identity') IS NULL
            AND julianday(created_at)>julianday(?) ORDER BY created_at DESC LIMIT 24
        """, (stamp(utcnow() - evidence_claims.PROOF_KEEP),))]
        proofs = proof_rows(store, ids)
        model = store.settings()['detector_path'] if proofs else ''
    vision = LocalVision(store.root, Path(model).expanduser() if model else None, device='cpu')
    for oid, proof in proofs.items():
        data = proof['data']
        boxes = data.get('using_boxes', [])
        if (not reviewed_use(store, oid, data, proof['due_at']) or len(boxes) != 2
                or not all(evidence_claims.valid_camera_box(box) for box in boxes)):
            continue
        paths = [evidence_claims.proof_path(store.root, oid, panel) for panel in ('using1', 'using2')]
        if not all(paths):
            continue
        try:
            captures = [{'at': at, 'cues': vision.describe_person(path.read_bytes(), box)[0]}
                        for path, box, at in zip(paths, boxes, data['using_at'])]
        except Exception:
            log.warning('Appearance cues unavailable for reviewed use on dish %s', oid, exc_info=True)
            continue
        with store.lock, store.conn:
            current = store.conn.execute('SELECT status,data FROM proofs WHERE obligation_id=?', (oid,)).fetchone()
            if current and current['status'] == 'ready' and json.loads(current['data']) == data:
                store.conn.execute('UPDATE proofs SET data=? WHERE obligation_id=?',
                                   (json.dumps(data | {'use_identity': captures}), oid))


def candidate(store, ids, proofs, *, weights=None, before=None):
    """Agree across both use photos of every dish. Arrival and proximity carry zero weight."""
    matches, scores, frames = set(), [], []
    for oid in ids:
        proof = proofs.get(oid)
        if not proof or not reviewed_use(store, oid, proof['data'], proof['due_at']):
            return None
        data = proof['data']
        captures = data.get('use_identity')
        if not isinstance(captures, list) or [c.get('at') for c in captures] != data['using_at']:
            return None
        for index, capture in enumerate(captures, 1):
            at = datetime.fromtimestamp(capture['at'], timezone.utc)
            resident, score, _, _ = store.suggest_identity(capture['cues'], at=at, weights=weights or {},
                exclude_obligations=ids, before=before, confirmed_before=before)
            if resident is None or score is None:
                return None
            matches.add(resident)
            scores.append(score)
            frames.append({'dish_id': oid, 'panel': f'using{index}', 'at': evidence_claims.at_iso(capture['at'])})
    if len(matches) != 1:
        return None
    return {'resident_id': matches.pop(), 'score': min(scores), 'frames': frames}


def historical_cases(store):
    """Include named visits with missing use evidence in the coverage denominator."""
    rows = [dict(r) for r in store.conn.execute("""
        SELECT o.* FROM obligations o JOIN residents r ON r.id=o.resident_id
        WHERE o.named_at IS NOT NULL AND o.confidence='confirmed' AND r.active=1
          AND o.source NOT IN ('manual','demo') AND o.attribution IS NOT 'camera'
          AND o.lifecycle NOT IN ('dismissed','disputed') AND o.dispute_state IS NOT 'open'
    """)]
    by_id = {r['id']: r for r in rows}
    visits = house_visits.catalog(store, list(by_id))
    aliases = house_visits.duplicate_map(store, visits)
    influenced = {r[0] for r in store.conn.execute("SELECT DISTINCT obligation_id FROM events WHERE event=?", (ANSWER,))}
    for group in house_visits.groups(rows, [], visits=visits, duplicates=aliases):
        ids = group['dish_ids']
        if (set(ids) != set(group['all_dish_ids']) or any(by_id[oid]['house_split'] for oid in ids)
                or influenced.intersection(ids)):
            continue
        if len(truth := {by_id[oid]['resident_id'] for oid in ids}) != 1:
            continue
        yield {'id': group['id'], 'ids': ids, 'truth': truth.pop(),
               'at': min(parse_stamp(by_id[oid]['created_at']) for oid in ids)}


def replay_weights(store, oldest):
    """Use the adopted appearance weights only if they predate the replay."""
    try:
        receipt = json.loads((store.root / IDENTITY_WEIGHTS_FILE).read_text())
        if oldest is not None and parse_stamp(receipt['at']) < oldest:
            return receipt['weights']
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {}


def evaluate(store, *, now=None):
    """Replay capture-time galleries, calibrating on earlier local days only."""
    now = now or utcnow()
    from .league import timezone as house_timezone

    zone = house_timezone()
    cases = sorted(historical_cases(store), key=lambda r: r['at'])
    weights = replay_weights(store, cases[0]['at'] if cases else None)
    days = sorted({r['at'].astimezone(zone).date() for r in cases})
    split = days[max(1, len(days) * 2 // 3)] if len(days) >= 2 else None
    proofs = proof_rows(store, [oid for case in cases for oid in case['ids']])
    tune, test = [], []
    for case in cases:
        result = candidate(store, case['ids'], proofs, weights=weights, before=case['at'])
        target = tune if split is not None and case['at'].astimezone(zone).date() < split else test
        target.append({'truth': case['truth'], 'guess': result['resident_id'] if result else None,
                       'score': result['score'] if result else None})

    def report(data, threshold):
        rows = [r if threshold is not None and r['score'] is not None and r['score'] >= threshold
                else r | {'guess': None} for r in data]
        return {k: v for k, v in summary(rows, 'capture_time_local_day_holdout').items() if k != 'rows'}

    threshold = None
    for band in DISPLAY_THRESHOLDS:
        measured = report(tune, band)
        if measured['guesses'] >= 20 and measured['precision'] >= AUTO_MIN_ACCURACY:
            threshold = band
            break
    held_out = report(test, threshold)
    active = held_out['guesses'] >= 10 and held_out['precision'] >= AUTO_MIN_ACCURACY
    return {'policy': POLICY, 'at': stamp(now), 'cases': len(cases),
            'candidate_cases': sum(r['guess'] is not None for r in [*tune, *test]),
            'holdout_start_day': split.isoformat() if split else None,
            'threshold': threshold, 'active': active, 'weights': weights,
            'calibration': report(tune, threshold), 'held_out': held_out}


def calibration(store):
    try:
        report = json.loads((store.root / REPORT).read_text())
        if report['policy'] == POLICY:
            return report
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def active_calibration(store):
    report = calibration(store)
    if report and report['active'] and parse_stamp(report['at']) > utcnow() - LOOKBACK:
        return report
    return None


def refresh(store):
    collect_use_cues(store)
    with store.lock:
        result = evaluate(store)
        _write(store.root / REPORT, result)
    return result


def offer(house, visit, actor):
    store = house.store
    if not visit['can_suggest']:
        return None
    report = active_calibration(store)
    if not report:
        return None
    ids = visit['dish_ids']
    with store.lock:
        result = candidate(store, ids, proof_rows(store, ids), weights=report.get('weights'))
        if not result or result['score'] < report['threshold']:
            return None
        person = next((p for p in store.residents() if p['id'] == result['resident_id'] and p['active']), None)
        if not person:
            return None
    claims = {(c['dish_id'], c.get('panel'), c['at']): c for c in visit['claims'] if c['image_url']}
    # Show the latest checked use photo per dish. Earlier activity can provide
    # a playback shortcut to that same use. Its people never vote on a name.
    from fastapi import HTTPException

    from . import house_presence

    evidence = []
    for frame in result['frames']:
        if frame['panel'] != 'using2':
            continue
        claim = claims.get((frame['dish_id'], frame['panel'], frame['at']))
        if not claim:
            return None
        at = parse_stamp(frame['at']).timestamp()
        try:
            moments = house_presence.moments(house, frame['dish_id'], actor['id'])['moments']
        except HTTPException:
            moments = []
        earlier = at if any(m['start'] <= at <= m['end'] for m in moments) else None
        evidence.append(frame | {'image_url': claim['image_url'], 'earlier_activity_at': earlier})
    data = result | {'visit_id': visit['id'], 'actor_id': actor['id'], 'calibrated_at': report['at'],
                     'confidence': report['held_out']['precision']}
    with store.lock, store.conn:
        recent = store.conn.execute("""
            SELECT offer.id FROM events offer WHERE offer.event=? AND offer.obligation_id=? AND offer.data=?
            AND NOT EXISTS (SELECT 1 FROM events named WHERE named.obligation_id=offer.obligation_id
                AND named.event='house_named' AND named.id>offer.id)
            ORDER BY offer.id DESC LIMIT 1
        """, (OFFER, ids[0], json.dumps(data))).fetchone()
        if recent:
            receipt = recent['id']
        else:
            receipt = store.conn.execute("""
                INSERT INTO events(obligation_id,created_at,event,description,data) VALUES(?,?,?,?,?)
            """, (ids[0], stamp(), OFFER, 'Reviewed-use name suggested', json.dumps(data))).lastrowid
    return {'resident_id': person['id'], 'name': person['name'], 'suggestion_id': receipt,
            'basis': 'Appearance match in the reviewed use photos.',
            'score': result['score'], 'confidence': data['confidence'], 'evidence': evidence}


def answer(store, visit, actor, body, at):
    if actor is None or not body.get('suggestion_id'):
        return
    row = store.conn.execute("""
        SELECT offer.* FROM events offer WHERE offer.id=? AND offer.event=? AND offer.obligation_id=?
        AND NOT EXISTS (SELECT 1 FROM events answer WHERE answer.event=? AND answer.obligation_id=offer.obligation_id
            AND json_extract(answer.data,'$.suggestion_id')=offer.id)
    """, (body['suggestion_id'], OFFER, visit['dish_ids'][0], ANSWER)).fetchone()
    if not row:
        return
    suggested = json.loads(row['data'])
    if (suggested['visit_id'] != visit['id'] or suggested['actor_id'] != actor['id']
            or {frame['dish_id'] for frame in suggested['frames']} != set(visit['dish_ids'])):
        return
    store._event(row['obligation_id'], ANSWER, 'Resident answered a naming suggestion',
                 {'suggestion_id': row['id'], 'visit_id': visit['id'], 'actor_id': actor['id'],
                  'suggested_resident_id': suggested['resident_id'], 'resident_id': body['resident_id'],
                  'agreed': suggested['resident_id'] == body['resident_id']}, at=at)


def operator_metrics(store, *, now=None):
    since = stamp((now or utcnow()) - LOOKBACK)
    with store.lock:
        rows = store.conn.execute("""
            SELECT event, data FROM events WHERE event IN (?,?) AND created_at>=? ORDER BY id
        """, (OFFER, ANSWER, since)).fetchall()
    offered, answers = set(), {}
    for row in rows:
        data = json.loads(row['data'])
        if row['event'] == OFFER:
            offered.add(data['visit_id'])
        else:
            answers.setdefault(data['visit_id'], data['agreed'])
    confirmed = sum(answers.values())
    return {'calibration': calibration(store), 'last_14_days': {
        'offered_cases': len(offered), 'answered_cases': len(answers), 'confirmed': confirmed,
        'changed': len(answers) - confirmed, 'agreement': confirmed / len(answers) if answers else None}}
