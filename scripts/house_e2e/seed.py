"""Synthetic, repeatable store fixture; no cameras, private DBs or household images."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw

NAMES = "ezzy wren nico finn jules theo remy ari milo leo".split()


def jpeg(title: str) -> bytes:
    image = Image.new("RGB", (960, 540), "#182630")
    draw = ImageDraw.Draw(image)
    draw.rectangle((60, 180, 900, 470), fill="#53616b")
    draw.ellipse((200, 220, 480, 430), fill="#cccccc", outline="#eeeeee", width=8)
    draw.rectangle((475, 305, 730, 335), fill="#151515")
    draw.text((50, 40), "SYNTHETIC E2E FIXTURE - NOT HOUSEHOLD EVIDENCE", fill="white", font_size=25)
    draw.text((160, 185), "SYNTHETIC DEMO", fill="white", font_size=25)
    draw.text((50, 90), title, fill="#ffdb85", font_size=30)
    result = BytesIO()
    image.save(result, "JPEG", quality=85)
    return result.getvalue()


def filmstrip(title: str, when: datetime, kinds: list[str], *, arrival_seen: bool = True) -> tuple[bytes, dict]:
    from wash_dishes.filmstrip import render
    frames = [{'at': (when + timedelta(seconds=offset * 10)).timestamp(),
               'jpeg': jpeg(f"{title}: arrival frame {offset + 1}"), 'person_boxes': []} for offset in range(6)]
    boxes = [[.2 + i * .15, .5, .12, .22] for i in range(len(kinds))]
    item = {'dishes': [{'kind': k, 'quantity': 1} for k in kinds], 'location': 'Counter', 'box': boxes[0]}
    picture = render(item, frames, boxes=boxes, already_at=when.timestamp() if not arrival_seen else None)
    return picture, {'frames': [{k: v for k, v in f.items() if k != 'jpeg'} for f in frames],
                     'window': {'arrival_recorded': arrival_seen, 'before': when.timestamp(), 'after': (when + timedelta(seconds=50)).timestamp()}}


def use_proof(store, oid, when, vector, *, pictures=False):
    at = when.timestamp()
    box = [.2, .2, .3, .4]
    times = [at - 30, at - 10]
    data = {'before_at': at - 120, 'using_at': times, 'late_at': at + 120, 'late_box': box,
            'review': {'passed': True, 'scores': {'linked': 2}},
            'use_identity': [{'at': t, 'cues': {'head': vector}} for t in times]}
    if pictures:
        folder = store.root / 'proofs' / str(oid)
        folder.mkdir(parents=True)
        for panel in ('before', 'using1', 'using2', 'late'):
            (folder / f'{panel}.jpg').write_bytes(jpeg(f'Dish {oid}: {panel}'))
    with store.conn:
        store.conn.execute("INSERT INTO proofs VALUES(?,'ready',?,?)",
                           (oid, when.isoformat(), json.dumps(data)))


def seed(app) -> dict:
    from wash_dishes import league
    from wash_dishes.store import stamp

    store, media = app.state.store, app.state.media
    if store.residents():
        raise RuntimeError("Refusing to seed a nonempty database")
    residents = {name: store.add_resident(name.title())["id"] for name in NAMES}
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    # Model a league that began two weeks ago; history must never rely on backfill
    # before the league's first run.
    league.close_weeks(store, now=monday - timedelta(days=14))
    # Current-week times remain in the past, even on Monday morning. A short
    # fixture deadline avoids a wall-clock freeze or product test-only clock.
    store.set_settings({"deadline_minutes": 1})
    at = min(monday + timedelta(hours=14), now - timedelta(minutes=5))
    if at < monday:
        raise RuntimeError("Run after Monday 00:05 house time so current-week overdue fixtures can exist")
    visits = []
    for index, (kinds, when) in enumerate([(["pan", "plate", "bowl"], at + timedelta(seconds=90)), (["cup"], at + timedelta(seconds=45)),
                                          (["pot"], at),
                                          (["plate"], monday - timedelta(days=14) + timedelta(hours=14))]):
        ids = []
        visit_id = f"e2e-visit-{index + 1}"
        for kind in kinds:
            item = store.create_obligation(None, [{"kind": kind, "quantity": 1}], "Synthetic E2E",
                                           source="camera", at=when, candidate=True, location="Counter",
                                           handler_key=visit_id, track_key=f"{visit_id}-{kind}")
            oid = item["id"]
            ids.append(oid)
            media.save_snapshot(oid, jpeg(f"{visit_id}: {kind}"), "Dish left unattended", at=when)
            media.save_snapshot(oid, jpeg(f"{visit_id}: {kind} still out"),
                                "Matching dish still visible after the deadline", at=when + timedelta(minutes=2))
            full_at = when + timedelta(hours=6)
            if full_at <= now:
                store.record_seen(oid, full_at)
            else:
                # Before Monday has six hours of footage, a late wash by a
                # different housemate supplies the same full-weight fixture.
                store.record_seen(oid, when + timedelta(minutes=2))
                with store.conn:
                    store.conn.execute('INSERT INTO house_cleanup_reports VALUES(?,?,?)',
                                       (oid, residents['leo'], stamp(when + timedelta(minutes=3))))
            if index == 0:
                use_proof(store, oid, when, [1, 0, 0], pictures=True)
        evidence_id = f"e2efilmstrip{index + 1}"
        filename = evidence_id + ".jpg"
        picture, capture = filmstrip(visit_id, when, kinds, arrival_seen=index != 1)
        if index == 0:
            person_box = [.2, .1, .4, .8]
            for frame in capture['frames'][1:-1]:
                frame['person_boxes'] = [person_box]
            identity_id = media.save_snapshot(ids[0], jpeg('Synthetic arrival visitor'), 'Person shown in arrival visit',
                at=when + timedelta(seconds=20), capture={'identity_source': 'arrival_visit', 'visit_id': visit_id,
                    'person_box': person_box, 'cues': {'head': [1, 0, 0]}, 'context': None})
            capture['identity_evidence_id'] = identity_id
        (store.root / "media" / filename).write_bytes(picture)
        store.add_evidence(ids[0], evidence_id, filename, "filmstrip", "arrival", at=when,
                           expires=now + timedelta(days=30),
                           capture=capture | {"visit_id": visit_id, "obligation_ids": ids})
        visits.append({"id": visit_id, "dish_ids": ids, "points": sum(2 if k in ("pot", "pan") else 1 for k in kinds),
                       "evidence_id": evidence_id, "closed": index == 3})
    # Separate older appearance labels, threshold selection and more recent holdout visits.
    from wash_dishes.house_suggestions import refresh

    for index, name in enumerate(("theo", "milo")):
        captured = now - timedelta(days=12)
        item = store.create_obligation(None, [{'kind': 'cup', 'quantity': 1}], candidate=True, at=captured)
        vector = [1, 0, 0] if index == 0 else [0, 1, 0]
        store.add_person_sample(item['id'], vector, at=captured, cue='head')
        store.action(item['id'], 'confirm', resident_id=residents[name], now=captured + timedelta(minutes=1))
        with store.conn:
            store.conn.execute('UPDATE obligations SET archived_at=? WHERE id=?', (stamp(now), item['id']))
    for day in range(3):
        for index in range(12):
            captured = (monday - timedelta(days=5-day)).replace(hour=10) + timedelta(minutes=20*index)
            vector = [1, 0, 0] if index % 2 == 0 else [0, 1, 0]
            item = store.create_obligation(None, [{"kind": "cup", "quantity": 1}], source="camera",
                                           candidate=True, at=captured)
            use_proof(store, item['id'], captured, vector)
            store.action(item['id'], 'confirm', resident_id=residents['theo' if index % 2 == 0 else 'milo'],
                         now=captured + timedelta(minutes=5))
            with store.conn:
                store.conn.execute('UPDATE obligations SET archived_at=? WHERE id=?', (stamp(now), item['id']))
    if not refresh(store)['active']:
        raise RuntimeError('Synthetic use cases did not earn the chronological naming gate')
    from wash_dishes import learning
    evidence = store.conn.execute("SELECT id,obligation_id FROM evidence WHERE kind='snapshot' ORDER BY created_at DESC LIMIT 1").fetchone()
    with store.conn:
        learning.add_question(store, source='e2e-help', task='present', evidence_id=evidence['id'], obligation_id=evidence['obligation_id'], box=[.2,.4,.3,.35])
    league.override(store, residents["ezzy"])
    return {"residents": residents, "visits": visits, "week_start": monday.date().isoformat(),
            "closed_start": (monday - timedelta(days=14)).date().isoformat(), "seeded_at": now.isoformat()}
