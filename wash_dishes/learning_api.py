"""Authenticated teaching endpoints; signed retained photos never expose filesystem paths."""
from __future__ import annotations

import hashlib
import hmac
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from . import house_cleanup, learning, learning_cases, learning_jobs
from .scheduled import overview as scheduled_overview
from .store import parse_stamp, stamp, utcnow


class Answer(BaseModel):
    model_config = ConfigDict(extra='forbid')
    answer: str = Field(max_length=30)
    value: dict | int | None = None
    visit_id: str | None = Field(default=None, max_length=200)


class Displayed(BaseModel):
    model_config = ConfigDict(extra='forbid')
    visit_id: str | None = Field(default=None, max_length=200)


class Correct(BaseModel):
    model_config = ConfigDict(extra='forbid')
    task: str


class SightingFeedback(BaseModel):
    model_config = ConfigDict(extra='forbid')
    evidence_id: str = Field(min_length=1, max_length=128)


def install(app, house, authenticated):
    store = house.store
    router = APIRouter()

    def safe(call):
        try:
            with store.lock, store.conn:
                return call()
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    def media_url(q, actor):
        exp = int(utcnow().timestamp()) + 1800
        message = f"learning:{q['id']}:{actor}:{exp}"
        sig = hmac.new(house.media_key, message.encode(), hashlib.sha256).hexdigest()
        return f"{house.config.public_origin}/house/learning-media/{q['id']}?actor={actor}&exp={exp}&sig={sig}"

    def card(q, actor):
        url = media_url(q, actor)
        box = json.loads(q['box']) if isinstance(q['box'], str) else q['box']
        return {k: q[k] for k in ('id', 'task', 'reason', 'captured_at')} | {
            'box': box, 'image_url': url, 'other_image_url': url + '&other=1' if q['other_evidence_id'] else None}

    @router.get('/house/api/learning')
    def questions(resident=Depends(house.resident)):
        actor = resident['id']
        with house.week_budget.admit(f"user:{actor}"):
            cards = safe(lambda: learning.queue(store, actor))
            return safe(lambda: learning.progress(store, actor)) | {'questions': [card(q, actor) for q in cards]}

    @router.post('/house/api/visits/{visit_id}/learning-prompt')
    def case_prompt(visit_id: str, body: Displayed, resident=Depends(house.resident)):
        if body.visit_id is not None:
            raise HTTPException(400, 'Use the visit in the request path.')
        actor = resident['id']
        q = safe(lambda: learning_cases.offer(house, visit_id, actor))
        return {'visit_id': visit_id, 'question': card(q, actor) if q else None}

    @router.post('/house/api/learning/{qid}/displayed')
    def displayed(qid: int, body: Displayed, resident=Depends(house.resident)):
        actor = resident['id']
        if body.visit_id:
            return safe(lambda: learning_cases.displayed(store, body.visit_id, qid, actor))

        def save():
            if not store.conn.execute('SELECT 1 FROM learning_asks WHERE question_id=? AND actor_id=?',
                                      (qid, actor)).fetchone():
                raise HTTPException(404, 'This camera question was not offered to you.')
            store.conn.execute('INSERT OR IGNORE INTO learning_displays VALUES(?,?,?)', (qid, actor, stamp()))
            return {'ok': True}

        return safe(save)

    @router.post('/house/api/learning/{qid}/answer')
    def answer(qid: int, body: Answer, resident=Depends(house.resident)):
        actor = resident['id']
        if body.visit_id:
            return safe(lambda: learning_cases.answer(store, body.visit_id, qid, actor, body.answer, body.value))
        return safe(lambda: learning.answer(store, qid, actor, body.answer, body.value))

    @router.post('/house/api/learning/labels/{label_id}/undo')
    def undo(label_id: int, resident=Depends(house.resident)):
        return safe(lambda: learning.undo(store, label_id, resident['id']))

    @router.post('/house/api/visits/{visit_id}/feedback')
    def correction(visit_id: str, body: Correct, resident=Depends(house.resident)):
        if body.task not in ('present', 'kind', 'missed'):
            raise HTTPException(400, 'Choose presence, kind or a missed dish.')
        # Resolve through the existing house projection; clients cannot submit arbitrary private photos.
        visit = next((v for v in house.week(None, resident)['visits'] if v['id'] == visit_id), None)
        if not visit:
            raise HTTPException(404, 'That visit is no longer available.')
        def create():
            oid = visit['dish_ids'][0]
            evidence = store.conn.execute("SELECT * FROM evidence WHERE obligation_id=? AND kind='snapshot' AND expired=0 AND coalesce(json_extract(capture,'$.identity_source'),'')='' AND label NOT LIKE 'Person%' AND label!='Who put it down (from footage)' ORDER BY created_at DESC LIMIT 1", (oid,)).fetchone()
            if not evidence:
                raise ValueError('The original frame is no longer kept.')
            item = store.obligation(oid)
            qid = learning.add_question(store, source=f"evidence:{evidence['id']}:{body.task}", task=body.task,
                evidence_id=evidence['id'], obligation_id=oid, box=(json.loads(item['box']) if isinstance(item.get('box'), str) else item.get('box')) if body.task != 'missed' else None,
                priority=10, reason='A housemate flagged this box')
            store.conn.execute('UPDATE learning_questions SET priority=max(priority,10),reason=? WHERE id=?', ('A housemate flagged this box', qid))
            # Interested people may flag an error, but cannot independently confirm it.
            return {'question_id': qid, 'independent_review': resident['id'] in learning.interested(store, learning.question(store, qid))}
        return safe(create)

    @router.post('/house/api/dishes/{oid}/sightings/feedback')
    def flag_sighting(oid: int, body: SightingFeedback, resident=Depends(house.resident)):
        def save():
            item = next((r for r in house_cleanup.items(store, utcnow()) if r['id'] == oid), None)
            if not item or not item.get('sightings'):
                raise HTTPException(404, 'These sightings are no longer available.')
            learning_cases.ensure_open(store, oid)
            photo = item['sightings'][-1]
            if body.evidence_id != photo['id']:
                raise HTTPException(409, 'The later photo changed. Open the sightings again.')
            evidence = store.evidence(photo['id'])
            if not house.media.safe_path(evidence['filename']).is_file():
                raise HTTPException(404, 'The later photo is no longer kept.')
            qid = learning.add_question(store, source=f"sighting:{photo['id']}:present", task='present',
                                        evidence_id=photo['id'], obligation_id=oid, box=photo['box'],
                                        priority=10, reason='A housemate flagged the marked object')
            question = learning.question(store, qid)
            actor = resident['id']
            independent = actor not in learning.interested(store, question)
            if independent:
                existing = store.conn.execute("""SELECT answer FROM learning_labels
                    WHERE question_id=? AND actor_id=? AND undone_at IS NULL""", (qid, actor)).fetchone()
                if existing and existing['answer'] != 'no':
                    raise HTTPException(409, 'Undo your earlier answer in Help the camera before changing it.')
                if not existing:
                    learning.answer(store, qid, actor, 'no', source='house:sighting', require_ask=False)
            return {'question_id': qid, 'independent_review': not independent}

        return safe(save)

    @router.get('/house/learning-media/{qid}')
    def image(qid: int, actor: int, exp: int, sig: str, other: bool = False):
        now = utcnow()
        message = f'learning:{qid}:{actor}:{exp}'
        expected = hmac.new(house.media_key, message.encode(), hashlib.sha256).hexdigest()
        if not int(now.timestamp()) < exp <= int(now.timestamp()) + 1800 or not hmac.compare_digest(expected, sig):
            raise HTTPException(403, 'Refresh Help the camera to see this picture.')
        def resolve():
            q = learning.question(store, qid)
            store._resident(actor)
            asked = store.conn.execute('''SELECT 1 FROM learning_asks WHERE question_id=? AND actor_id=?
                UNION ALL SELECT 1 FROM learning_case_offers WHERE question_id=? AND actor_id=?''',
                (qid, actor, qid, actor)).fetchone()
            if actor in learning.interested(store, q) or not asked:
                raise ValueError('This question requires someone independent.')
            e = store.evidence(q['other_evidence_id'] if other else q['evidence_id'])
            if not e or e['expired'] or parse_stamp(e['expires_at']) <= now:
                raise ValueError('This picture is no longer kept.')
            path = house.media.safe_path(e['filename'])
            if not path.is_file():
                raise ValueError('This picture is no longer kept.')
            return path
        return FileResponse(safe(resolve), media_type='image/jpeg', headers={'Cache-Control': 'private, no-store'})

    @router.get('/api/learning', dependencies=[Depends(authenticated)])
    def operator():
        def overview():
            conflicts = [dict(q) for q in store.conn.execute('SELECT * FROM learning_questions') if learning.verdict(store, dict(q))['state'] == 'conflict']
            for q in conflicts:
                q['labels'] = [dict(r) for r in store.conn.execute('SELECT * FROM learning_labels WHERE question_id=? AND undone_at IS NULL', (q['id'],))]
            return learning.progress(store, None) | {'conflicts': conflicts, 'models': list(learning_jobs.ARTIFACTS),
                                                     'scheduled_jobs': scheduled_overview(store.root),
                                                     'house_outcomes': house_cleanup.outcomes(store, utcnow())}
        return safe(overview)

    @router.post('/api/learning/{qid}/resolve', dependencies=[Depends(authenticated)])
    def resolve(qid: int, body: Answer):
        def save():
            # Replacement resolution remains auditable and undoable.
            old = store.conn.execute('SELECT id FROM learning_labels WHERE question_id=? AND actor_id IS NULL AND undone_at IS NULL', (qid,)).fetchall()
            for row in old:
                learning.undo(store, row['id'], None)
            return learning.answer(store, qid, None, body.answer, body.value, source='operator')
        return safe(save)

    @router.post('/api/learning/labels/{label_id}/undo', dependencies=[Depends(authenticated)])
    def operator_undo(label_id: int):
        return safe(lambda: learning.undo(store, label_id, None))

    @router.post('/api/learning/rollback/{model}', dependencies=[Depends(authenticated)])
    def rollback(model: str):
        try:
            return learning_jobs.rollback(store, model)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    app.include_router(router)
