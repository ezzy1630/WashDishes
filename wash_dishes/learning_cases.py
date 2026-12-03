"""An optional camera-teaching prompt tied to a resident's uncertain case."""
from __future__ import annotations

import json

from fastapi import HTTPException

from . import evidence_claims, league, learning
from .store import parse_stamp, stamp, utcnow


def ensure_open(store, oid):
    try:
        league.assert_unfrozen(store, store.obligation(oid))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


def retained(store, q):
    now = utcnow()
    ids = [q['evidence_id']]
    if q['other_evidence_id']:
        ids.append(q['other_evidence_id'])
    return all((photo := store.evidence(eid)) and not photo['expired']
               and parse_stamp(photo['expires_at']) > now for eid in ids)


def offer(house, visit_id, actor_id):
    store = house.store
    skipped = store.conn.execute('SELECT 1 FROM house_hidden_visits WHERE resident_id=? AND visit_id=?',
                                 (actor_id, visit_id)).fetchone()
    correction = store.conn.execute('SELECT obligation_ids FROM house_visit_verdicts WHERE by_id=? AND visit_id=?',
                                    (actor_id, visit_id)).fetchone()
    if not (skipped or correction):
        return None
    visit = house.visit_group(visit_id, allow_member=bool(skipped))
    ids = visit['dish_ids']
    if correction and set(ids) != set(json.loads(correction['obligation_ids'])):
        return None
    for oid in ids:
        ensure_open(store, oid)
    old = store.conn.execute('SELECT * FROM learning_case_offers WHERE visit_id=? AND actor_id=?',
                             (visit_id, actor_id)).fetchone()
    if old:
        q = learning.question(store, old['question_id'])
        return q if old['label_id'] is None and available(store, q, actor_id) else None
    now = utcnow()
    day = stamp(now)[:10]
    if learning.asks_today(store, actor_id, day) >= learning.DAILY_CAP:
        return None

    for oid in ids:
        photos = [e for e in reversed(house.evidence_for([oid]))
                  if e['obligation_id'] == oid and not e['expired'] and parse_stamp(e['expires_at']) > now
                  and (c := evidence_claims.snapshot_claim(oid, e)) and c['kind'] in ('presence', 'late')
                  and house.media.safe_path(e['filename']).is_file()]
        if not photos:
            continue
        photo = photos[0]
        other = next((candidate for candidate in photos[1:] if candidate['created_at'] != photo['created_at']), None)
        task = 'same' if other else 'present'
        reason = 'Do these photos show the same physical dish?' if other else 'Is the dish visible in this photo?'
        capture = json.loads(photo['capture'])
        source = (f"case-same:{photo['id']}:{other['id']}" if other else f"evidence:{photo['id']}:present")
        qid = learning.add_question(store, source=source, task=task, evidence_id=photo['id'], obligation_id=oid,
                                    other_evidence_id=other['id'] if other else None,
                                    box=capture.get('box'), priority=5, reason=reason)
        q = learning.question(store, qid)
        if (not available(store, q, actor_id) or store.conn.execute(
                'SELECT 1 FROM learning_asks WHERE question_id=? AND actor_id=?', (qid, actor_id)).fetchone()):
            continue
        store.conn.execute('INSERT INTO learning_case_offers VALUES(?,?,?,?,NULL,NULL)',
                           (visit_id, actor_id, qid, stamp(now)))
        return q
    return None


def available(store, q, actor_id):
    return (actor_id not in learning.interested(store, q) and retained(store, q)
            and learning.verdict(store, q)['state'] == 'pending'
            and not store.conn.execute('SELECT 1 FROM learning_labels WHERE question_id=? AND actor_id=? AND undone_at IS NULL',
                                       (q['id'], actor_id)).fetchone())


def receipt(store, visit_id, qid, actor_id):
    offer = store.conn.execute('SELECT * FROM learning_case_offers WHERE visit_id=? AND question_id=? AND actor_id=?',
                               (visit_id, qid, actor_id)).fetchone()
    if not offer:
        raise HTTPException(404, 'This camera question was not offered for your visit.')
    q = learning.question(store, qid)
    ensure_open(store, q['obligation_id'])
    if not retained(store, q) or actor_id in learning.interested(store, q):
        raise HTTPException(409, 'This camera question is no longer available.')
    return dict(offer), q


def displayed(store, visit_id, qid, actor_id):
    receipt(store, visit_id, qid, actor_id)
    store.conn.execute('UPDATE learning_case_offers SET displayed_at=? WHERE visit_id=? AND actor_id=? AND displayed_at IS NULL',
                       (stamp(), visit_id, actor_id))
    return {'ok': True}


def answer(store, visit_id, qid, actor_id, response, value):
    offer, q = receipt(store, visit_id, qid, actor_id)
    if not offer['displayed_at']:
        raise HTTPException(409, 'Show this camera question before answering.')
    if offer['label_id']:
        old = store.conn.execute('SELECT * FROM learning_labels WHERE id=?', (offer['label_id'],)).fetchone()
        cleaned = learning.clean_answer(q['task'], response, value, actor_id)
        if not old['undone_at'] and old['answer'] == response and json.loads(old['value']) == cleaned:
            return {'id': old['id'], 'state': learning.verdict(store, q)['state']}
        raise HTTPException(409, 'This camera question already has a response.')
    result = learning.answer(store, qid, actor_id, response, value, source='house:case', require_ask=False)
    store.conn.execute('UPDATE learning_case_offers SET label_id=? WHERE visit_id=? AND actor_id=?',
                       (result['id'], visit_id, actor_id))
    return result
