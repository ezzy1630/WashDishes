"""Current cleanup queue and resident reports, separate from scoring and inventory."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from statistics import median

from fastapi import HTTPException

from . import evidence_claims, house_verdicts, house_visits, league
from .store import parse_stamp, stamp, utcnow
from .vision import box_iou

VISIBLE_FOR = timedelta(minutes=30)
EMPTY_FOR = timedelta(hours=1)


def report_refuted(reported_at: datetime | None, last_seen_at: datetime) -> bool:
    return reported_at is not None and last_seen_at >= reported_at + VISIBLE_FOR


def empty_spot_at(row, *, sink):
    """Only settled pickup observations establish an empty spot. A miss or gap cannot."""
    if sink or row['latest_movement'] != 'dish_picked_up':
        return None
    movement = json.loads(row['movement_data'] or '{}')
    if movement.get('area_role') == 'sink':
        return None
    if checked_at := movement.get('checked_at'):
        return parse_stamp(checked_at)
    if ' picked up from ' in row['movement_description']:
        return parse_stamp(row['movement_at'])
    return None


def activity_receipt(root, oid, sightings):
    folder = root/'activity-reviews'/str(oid)
    try:
        if folder.is_symlink() or folder.parent.is_symlink():
            return None
        paths = [folder/name for name in ('review.json', 'activity1.jpg', 'activity2.jpg')]
        if any(not p.is_file() or p.is_symlink() for p in paths):
            return None
        packet = json.loads(paths[0].read_bytes())
        first, _ = sightings
        frames = packet['frames']
        # Handling is traced from the original sighting. A newer verified
        # deadline photo at the same spot can replace the previous later panel.
        if (packet['first'] == first['id'] and len(frames) == 2
                and 0 < frames[0]['at'] < frames[1]['at'] <= parse_stamp(first['at']).timestamp()
                and all(evidence_claims.valid_camera_box(f[k]) for f in frames for k in ('box','person_box'))):
            return packet
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def sightings(connection, ids, now):
    """Pair actual observations at the same spot. The pair makes no claim about use or washing."""
    if not ids:
        return {}
    rows = connection.execute("""
        SELECT e.obligation_id,e.id,e.created_at,e.capture FROM evidence e
        JOIN obligations o ON o.id=e.obligation_id
        WHERE e.obligation_id IN (SELECT value FROM json_each(?)) AND e.kind='snapshot'
          AND e.expired=0 AND e.expires_at>? AND e.created_at<=?
          AND ((json_extract(e.capture,'$.stage')='leaving' AND e.created_at<o.due_at
                AND e.label IN ('Dish left unattended','First observed here; deposit time unknown'))
            OR (json_extract(e.capture,'$.stage')='later' AND e.created_at>=o.due_at
                AND e.label LIKE 'Matching dish still visible after the deadline%'))
        ORDER BY e.obligation_id,e.created_at,e.id
    """, (json.dumps(ids), stamp(now), stamp(now)))
    first, pairs = {}, {}
    for row in rows:
        oid = row['obligation_id']
        capture = json.loads(row['capture'])
        box = capture.get('box')
        if capture.get('box_kind') != 'candidate_item' or not evidence_claims.valid_camera_box(box):
            continue
        photo = {'id': row['id'], 'at': row['created_at'], 'box': box}
        if capture['stage'] == 'leaving':
            first.setdefault(oid, photo)
        elif oid in first and box_iou(first[oid]['box'], box) >= .5:
            pairs[oid] = [first[oid], photo]
    return pairs


def items(store, now, oid=None):
    recent = stamp(now - VISIBLE_FOR)
    beginning, _ = league.week_times(league.week_bounds(now=now))
    if now < beginning + timedelta(hours=12):
        beginning -= timedelta(days=7)
    sinks = store.sink_locations()
    rows = store.conn.execute("""
        SELECT o.*, person.name AS resident_name, r.reported_at, r.resident_id AS reported_by,
            EXISTS(SELECT 1 FROM events n WHERE n.obligation_id=o.id
                   AND n.event IN ('confirm','reassign','house_named')) AS human_named,
            movement.event latest_movement, movement.created_at movement_at, movement.data movement_data,
            movement.description movement_description,
            EXISTS (SELECT 1 FROM events e WHERE e.obligation_id=o.id AND e.event='cleanup_candidate'
                AND e.created_at=o.resolved_at) seen_put_away
        FROM obligations o LEFT JOIN residents person ON person.id=o.resident_id
        LEFT JOIN house_cleanup_reports r ON r.obligation_id=o.id
        LEFT JOIN events movement ON movement.id=(SELECT e.id FROM events e WHERE e.obligation_id=o.id
            AND e.event IN ('dish_picked_up','dish_moved','dish_not_seen','dish_continuity_uncertain','dish_relinked','reopen')
            AND julianday(e.created_at)>=julianday(o.last_seen_at) ORDER BY e.id DESC LIMIT 1)
        WHERE (? IS NULL OR o.id=?) AND o.archived_at IS NULL
            AND (o.due_at>=? OR o.location_context IS NOT NULL
                 OR (o.lifecycle IN ('open','disputed') AND o.location IN (SELECT value FROM json_each(?))))
            AND (o.lifecycle IN ('open','disputed') OR r.reported_at IS NOT NULL OR movement.event='dish_picked_up'
                 OR (o.location_context IS NOT NULL AND o.resolved_at>=?) OR (? IS NOT NULL AND o.last_seen_at>=?))
            AND o.lifecycle!='dismissed'
            AND NOT EXISTS (SELECT 1 FROM house_verdicts v WHERE v.obligation_id=o.id)
            AND NOT EXISTS (SELECT 1 FROM incident_decisions d WHERE d.obligation_id=o.id
                AND json_extract(d.data,'$.condition') IN ('clean','not_dish'))
        ORDER BY o.due_at,o.id
        """, (oid, oid, stamp(beginning), json.dumps(sinks), recent, oid, recent)).fetchall()
    result = []
    stationary = set()
    for row in rows:
        context = json.loads(row['location_context']) if row['location_context'] else None
        sink = context['role'] == 'sink' if context else row['location'] in sinks
        active = row['lifecycle'] in ('open', 'disputed') and not row['resolved_at']
        last_seen = parse_stamp(row['last_seen_at'] or row['created_at'])
        empty_at = empty_spot_at(row, sink=sink)
        clear_at = max(empty_at, last_seen + EMPTY_FOR) if empty_at else None
        reported = parse_stamp(row['reported_at']) if row['reported_at'] else None
        refuted = report_refuted(reported, last_seen)
        reported_at = None if refuted else row['reported_at']
        verified_at = row['resolved_at'] if row['seen_put_away'] or (
            row['lifecycle'] == 'resolved' and row['cleaner_id'] is not None and row['closure_kind'] is None) else None
        if clear_at and clear_at <= now:
            verified_at = verified_at or stamp(clear_at)
        if verified_at and (oid is not None or verified_at >= recent or (reported_at and row['due_at'] >= stamp(beginning))):
            status = 'verified_removed'
        elif verified_at:
            continue
        elif reported_at and (oid is not None or row['due_at'] >= stamp(beginning) or reported_at >= stamp(beginning)):
            status = 'reported_washed'
        elif (oid is None and not sink and not context and not refuted and last_seen < now - EMPTY_FOR
              and row['latest_movement'] in ('dish_picked_up', 'dish_not_seen', 'dish_continuity_uncertain')):
            # The camera lost this dish over an hour ago without seeing its spot empty. Keep it off
            # Left out (it still counts for points) rather than listing it forever as unconfirmed.
            continue
        elif (active and (not context or context['role'] in ('dirty', 'sink'))
              or clear_at and clear_at > now or oid is not None and row['last_seen_at'] and row['last_seen_at'] >= recent):
            status = 'still_here' if refuted else 'out'
        else:
            continue
        item = {'id': row['id'], 'resident_name': row['resident_name'] if league.report_resident_id(dict(row)) is not None else None,
                'title': store.dish_description(json.loads(row['dishes'])),
                'location': context['name'] if context else row['location'],
                'last_seen_at': row['last_seen_at'], 'due_at': row['due_at'] if row['timing_known'] else None,
                'cleanup_status': status, 'reported_at': reported_at, 'reported_by': row['reported_by'] if reported_at else None,
                'removed_at': verified_at if status == 'verified_removed' else None}
        if status in ('out', 'still_here') and (empty_at or last_seen < now - VISIBLE_FOR
                or row['latest_movement'] in ('dish_picked_up', 'dish_not_seen', 'dish_continuity_uncertain')):
            item['visibility'] = 'last_seen'
        if not context and status in ('out', 'still_here'):
            stationary.add(row['id'])
        if context:
            if context['visibility'] == 'last_seen' or context['at'] < recent:
                item['visibility'] = 'last_seen'
            if context['evidence_id'] and (evidence := store.evidence(context['evidence_id'])):
                if not evidence['expired'] and parse_stamp(evidence['expires_at']) > now:
                    item['evidence_id'] = evidence['id']
                    item['evidence_at'] = evidence['created_at']
        result.append(item)
    aliases = house_visits.duplicate_map(store, house_visits.catalog(store, [item['id'] for item in result]))
    result = [item for item in result if item['id'] not in aliases]
    # A transferred or out-of-view dish uses its actual movement receipt instead.
    pairs = sightings(store.conn, [r['id'] for r in result if r['id'] in stationary], now)
    for item in result:
        if item['id'] in pairs:
            item['sightings'] = pairs[item['id']]
            if (store.root/'activity-reviews').is_dir():
                activity = activity_receipt(store.root, item['id'], item['sightings'])
                if activity:
                    item['handling_at'] = activity['frames'][0]['at']
    return result


def outcomes(store, now):
    """Completed observations in the past 30 days. Each dish contributes once per measure."""
    since = stamp(now - timedelta(days=30))
    measures = {'reported_washed': [], 'verified_removed': [], 'disputes_settled': []}
    for row in store.conn.execute("""
        SELECT o.created_at, o.resolved_at, o.timing_known, r.reported_at,
               (o.lifecycle='resolved' AND o.cleaner_id IS NOT NULL AND o.closure_kind IS NULL)
               OR EXISTS (SELECT 1 FROM events e WHERE e.obligation_id=o.id AND e.event='cleanup_candidate'
                          AND e.created_at=o.resolved_at) AS verified
        FROM house_cleanup_reports r JOIN obligations o ON o.id=r.obligation_id
        WHERE o.timing_known=1 AND (r.reported_at>=? OR o.resolved_at>=?)
    """, (since, since)):
        for key, end in [('reported_washed', row['reported_at']), ('verified_removed', row['resolved_at'] if row['verified'] else None)]:
            if end and end >= since:
                elapsed = (parse_stamp(end) - parse_stamp(row['created_at'])).total_seconds()
                if elapsed >= 0:
                    measures[key].append(elapsed)
    for row in store.conn.execute("SELECT dispute_at,dispute_settled_at FROM obligations WHERE dispute_settled_at>=? AND dispute_at IS NOT NULL", (since,)):
        elapsed = (parse_stamp(row[1]) - parse_stamp(row[0])).total_seconds()
        if elapsed >= 0:
            measures['disputes_settled'].append(elapsed)
    return {key: {'count': len(values), 'median_minutes': round(median(values) / 60, 1) if values else None}
            for key, values in measures.items()}


def report(store, oid, actor_id):
    now = utcnow()
    with store.lock:
        league.close_weeks(store, now=now)
        item = store.obligation(oid, now=now)
        if not item['location_context'] and item['location'] not in store.sink_locations():
            try:
                league.assert_unfrozen(store, item, now=now)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            if league.week_bounds(now=parse_stamp(item['followup_at']))['start'] < league.start_week(store, now=now):
                raise HTTPException(409, 'This cleanup case is outside the house league.')
        with store.conn:
            match = items(store, now, oid)
            if not match:
                raise HTTPException(404, 'That dish is no longer in the current cleanup list.')
            previous = match[0]
            if previous['cleanup_status'] == 'verified_removed' and previous['reported_by'] != actor_id:
                raise HTTPException(409, 'Removal is already recorded.')
            if previous['reported_by'] not in (None, actor_id):
                raise HTTPException(409, 'A housemate already reported washing this dish.')
            if previous['reported_by'] is None:
                store.conn.execute('''INSERT INTO house_cleanup_reports VALUES(?,?,?) ON CONFLICT(obligation_id)
                    DO UPDATE SET resident_id=excluded.resident_id,reported_at=excluded.reported_at''', (oid, actor_id, stamp(now)))
            return items(store, now, oid)[0]


def not_dish(store, oid, actor_id):
    now = utcnow()
    with store.lock:
        league.close_weeks(store, now=now)
        with store.dish_corrections():
            prior = store.conn.execute('SELECT verdict FROM house_verdicts WHERE obligation_id=?', (oid,)).fetchone()
            if prior and prior['verdict'] == 'not_dish':
                return {'verdict': 'not_dish'}
            item = next((item for item in items(store, now) if item['id'] == oid), None)
            if not item or item['cleanup_status'] not in ('out', 'still_here'):
                raise HTTPException(404, 'That dish is no longer in the current cleanup list.')
            store.mark_not_dish([oid], f'resident:{actor_id}')
            house_verdicts.mark(store, [oid], 'not_dish', actor_id)
            store.conn.execute('INSERT INTO house_visit_verdicts VALUES(?,?,?,?,?,?,?)',
                (f'dish-{oid}', 'not_dish', actor_id, stamp(now), None, json.dumps([oid]), item['title']))
            return {'verdict': 'not_dish'}
