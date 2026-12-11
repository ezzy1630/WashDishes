import io
import json
from datetime import timedelta
from urllib.parse import urlsplit

import pytest
import test_proofs
from PIL import Image
from test_house_api import as_person, house_client, late, operator, stored_visit, visit  # noqa: F401
from test_proofs import BOX, FakeJudge, found, jpeg, late_dish

from wash_dishes import (
    evidence_claims,
    house,
    house_cleanup,
    house_visits,
    league,
    learning,
    proof_review,
    proofs,
)
from wash_dishes import store as store_clock
from wash_dishes.store import parse_stamp, stamp, utcnow


def route(url):
    parts = urlsplit(url)
    return parts.path + ('?' + parts.query if parts.query else '')


def split_item(dish, resident, basis='firsthand'):
    return {'dish_id': dish['id'], 'resident_id': resident['id'] if resident else None, 'basis': basis}


def test_split_names_and_disputes_only_the_selected_dishes(house_client):  # noqa: F811
    c = house_client
    alex, bo, casey = c.people
    pan, bowl, plate = late(c), late(c, kind='bowl'), late(c, kind='plate')
    visit(c, [pan, bowl, plate])
    base = '/house/api/visits/trip-one'
    split = {'items': [split_item(pan, bo), split_item(bowl, casey, 'evidence'), split_item(plate, None)]}
    assert c.post(base + '/split', json=split, headers={'Authorization': ''}).status_code == 401
    assert c.post(base + '/split', json={'items': [split_item(pan, bo), split_item(pan, casey)]}).status_code == 400
    another = late(c)
    assert c.post(base + '/split', json={'items': [split_item(pan, bo), split_item(another, bo)]}).status_code == 400
    assert c.post(base + '/split', json={'items': [split_item(pan, bo),
        split_item(bowl, {'id': 999})]}).status_code == 400
    assert c.app.state.store.obligation(pan['id'])['resident_id'] is None

    saved = c.post(base + '/split', json=split)
    assert saved.status_code == 200, saved.text
    result = saved.json()
    dishes = {d['id']: d for d in result['dishes']}
    assert result['split'] and result['can_split'] and not result['can_name']
    assert dishes[pan['id']]['resident']['id'] == bo['id'] and dishes[pan['id']]['named_basis'] == 'firsthand'
    assert any(k['kind'] == 'firsthand' for k in dishes[pan['id']]['claims'])
    assert dishes[bowl['id']]['resident']['id'] == casey['id'] and dishes[bowl['id']]['named_basis'] == 'evidence'
    assert dishes[plate['id']]['resident'] is None
    replay = c.post(base + '/split', json=split)
    assert replay.status_code == 200 and replay.json()['dishes'] == result['dishes']
    assert c.post(base + '/name', json={'resident_id': alex['id']}).status_code == 409

    pan_url = f"/house/api/dishes/{pan['id']}"
    assert c.post(pan_url + '/dispute', json={}).status_code == 403
    as_person(c, 1)
    assert c.post(pan_url + '/dispute', json={'note': 'I only moved it.'}).status_code == 200
    assert c.post(pan_url + '/settle', json={'decision': 'not_them'}).status_code == 403
    assert c.post(base + '/split', json=split).status_code == 409
    standings = {r['resident_id']: r['points'] for r in c.get('/house/api/week').json()['standings']}
    assert standings[casey['id']] == 1 and standings.get(bo['id'], 0) == 0
    as_person(c, 0)
    assert c.post(pan_url + '/settle', json={'decision': 'not_them'}).status_code == 403
    as_person(c, 2)
    assert c.post(pan_url + '/settle', json={'decision': 'not_them'}).json()['resident'] is None
    assert c.post(f"/house/api/dishes/{plate['id']}/name",
                  json={'resident_id': alex['id'], 'basis': 'firsthand'}).json()['resident']['id'] == alex['id']
    assert c.app.state.store.obligation(bowl['id'])['resident_id'] == casey['id']


def test_split_dish_skip_survives_refresh_only_for_its_reviewer(house_client):  # noqa: F811
    c = house_client
    first, second, third = late(c), late(c, kind='plate'), late(c, kind='bowl')
    visit(c, [first, second, third])
    path = f"/house/api/dishes/{second['id']}/verdict"
    skip = {'verdict': 'cant_tell'}
    assert c.post(path, json=skip).status_code == 409
    assert c.post('/house/api/visits/trip-one/split', json={'items': [split_item(first, c.people[1])]}).is_success
    for _ in range(2):
        assert c.post(path, json=skip).json() == {'hidden': True}
    board = c.get('/house/api/week').json()
    available = [d['id'] for d in board['visits'][0]['dishes'] if d['can_name']]
    assert available == [third['id']] and board['unnamed_count'] == 1
    assert c.post(f"/house/api/visits/dish-{second['id']}/learning-prompt", json={}).is_success
    as_person(c, 2)
    board = c.get('/house/api/week').json()
    assert board['unnamed_count'] == 2 and next(d for d in board['dishes'] if d['id'] == second['id'])['can_name']
    assert c.post(f"/house/api/dishes/{second['id']}/name", json={'resident_id': c.people[0]['id']}).is_success
    as_person(c, 0)
    assert next(d for d in c.get('/house/api/week').json()['dishes'] if d['id'] == second['id'])['can_dispute']


def test_cleanup_sightings_need_two_retained_photos_at_the_same_spot(house_client):  # noqa: F811
    c, state = house_client, house_client.app.state
    now = utcnow()
    first = now - timedelta(hours=3)
    item = state.store.create_obligation(None, [{'kind': 'pan', 'quantity': 1}], source='vision',
                                         at=first, location='Stovetop', timing_known=False)
    oid = item['id']
    state.store.record_seen(oid, now)
    url = f'/house/api/dishes/{oid}/sightings.jpg'

    def snapshot(stage, at, color, box):
        stream = io.BytesIO()
        Image.new('RGB', (180, 120), color).save(stream, format='JPEG')
        label = 'First observed here; deposit time unknown' if stage == 'leaving' else 'Matching dish still visible after the deadline; still out'
        return state.media.save_snapshot(oid, stream.getvalue(), label, at=at,
                                         capture={'stage': stage, 'box_kind': 'candidate_item', 'box': box})

    box = [.25, .45, .12, .09]
    snapshot('leaving', first, 'gray', box)
    snapshot('later', first + timedelta(minutes=10), 'white', box)
    snapshot('later', now - timedelta(minutes=2), 'black', [.7, .45, .12, .09])
    assert c.get(url).status_code == 404
    match = snapshot('later', now, 'white', box)
    assert c.get(url, headers={'Authorization': ''}).status_code == 401
    response = c.get(url)
    assert response.is_success and Image.open(io.BytesIO(response.content)).format == 'JPEG'
    [card] = c.get('/house/api/week?compact=true').json()['cleanup_items']
    assert card['due_at'] is None and [p['at'] for p in card['sightings']] == [stamp(first), stamp(now)]
    assert card['resident_name'] is None
    rid = state.store.residents()[0]['id']
    with state.store.conn:
        state.store.conn.execute("UPDATE obligations SET resident_id=?,confidence='confirmed',named_at=? WHERE id=?", (rid, stamp(now), oid))
    [named] = c.get('/house/api/week?compact=true').json()['cleanup_items']
    assert named['resident_name'] == state.store.residents()[0]['name']
    assert c.get(url).content != response.content
    with state.store.conn:
        state.store.conn.execute("UPDATE obligations SET dispute_state='open' WHERE id=?", (oid,))
    assert c.get(url).content == response.content
    with state.store.conn:
        state.store.conn.execute("UPDATE obligations SET resident_id=NULL,confidence='uncertain',named_at=NULL,dispute_state=NULL WHERE id=?", (oid,))
    assert c.get(f'/house/api/dishes/{oid}/proof.jpg').status_code == 404
    flag = f'/house/api/dishes/{oid}/sightings/feedback'
    shown = {'evidence_id': match}
    assert c.post(flag, json=shown, headers={'Authorization': ''}).status_code == 401
    assert c.post(flag, json={'evidence_id': 'superseded-photo'}).status_code == 409
    first_vote = c.post(flag, json=shown)
    assert first_vote.is_success
    assert first_vote.json() == c.post(flag, json=shown).json()
    question = learning.question(state.store, first_vote.json()['question_id'])
    assert question['evidence_id'] == match and json.loads(question['box']) == box
    assert learning.verdict(state.store, question)['state'] == 'pending'
    as_person(c, 1)
    assert c.post(flag, json=shown).is_success
    decision = learning.verdict(state.store, question)
    assert decision['state'] == 'trusted' and decision['label']['answer'] == 'no'
    assert state.store.obligation(oid)['resident_id'] is None
    assert next(x for x in c.get('/house/api/week').json()['cleanup_items'] if x['id'] == oid)
    state.store.expire_evidence(match)
    assert c.post(flag, json=shown).status_code == 404
    assert c.get(url).status_code == 404


def test_cleanup_report_is_idempotent_and_needs_independent_removal_evidence(house_client):  # noqa: F811
    c, store = house_client, house_client.app.state.store
    item = store.create_obligation(None, [{'kind': 'cup', 'quantity': 1}], source='vision', location='Sink')
    url = f"/house/api/dishes/{item['id']}/washed"
    assert c.post(url, json={}, headers={'Authorization': ''}).status_code == 401
    before = c.get('/house/api/week').json()
    [cleanup] = before['cleanup_items']
    assert cleanup['cleanup_status'] == 'out' and cleanup['location'] == 'Sink'
    assert parse_stamp(cleanup['last_seen_at']) < parse_stamp(cleanup['due_at'])
    store.note_missing(item['id'], 'Sink')
    [hidden] = c.get('/house/api/week').json()['cleanup_items']
    assert hidden['cleanup_status'] == 'out' and hidden['visibility'] == 'last_seen'
    report = c.post(url, json={})
    assert report.status_code == 200, report.text
    assert report.json()['cleanup_status'] == 'reported_washed'
    assert c.post(url, json={}).json() == report.json()
    assert store.obligation(item['id'])['lifecycle'] == 'open'
    as_person(c, 1)
    assert c.post(url, json={}).status_code == 409
    assert c.get('/house/api/week').json()['cleanup_items'][0]['cleanup_status'] == 'reported_washed'
    assert store.propose_cleanup(item['id'])
    after = c.get('/house/api/week').json()
    assert after['cleanup_items'][0]['cleanup_status'] == 'verified_removed'
    assert before['standings'] == after['standings']
    operator(c)
    summary = c.get('/api/learning').json()['house_outcomes']
    assert summary['reported_washed']['count'] == summary['verified_removed']['count'] == 1
    assert summary['verified_removed']['median_minutes'] >= summary['reported_washed']['median_minutes'] >= 0
    assert summary['disputes_settled'] == {'count': 0, 'median_minutes': None}


def test_cleanup_report_returns_only_after_a_fresh_matching_sighting(house_client, monkeypatch):  # noqa: F811
    c, store = house_client, house_client.app.state.store
    now = utcnow()
    reported = now - timedelta(minutes=40)
    monkeypatch.setattr(house_cleanup, 'utcnow', lambda: reported)
    item = store.create_obligation(None, [{'kind': 'pan', 'quantity': 1}], at=reported, location='Counter')
    oid = item['id']
    url = f'/house/api/dishes/{oid}/washed'
    assert c.post(url, json={}).json()['cleanup_status'] == 'reported_washed'
    assert house_cleanup.items(store, now)[0]['cleanup_status'] == 'reported_washed'
    store.record_seen(oid, reported + timedelta(minutes=29, seconds=59))
    assert house_cleanup.items(store, now)[0]['cleanup_status'] == 'reported_washed'
    store.record_seen(oid, reported + timedelta(minutes=30))
    [out] = c.get('/house/api/week').json()['cleanup_items']
    assert out['cleanup_status'] == 'still_here' and out['reported_by'] is None
    as_person(c, 1)
    monkeypatch.setattr(house_cleanup, 'utcnow', lambda: now)
    assert c.post(url, json={}).json()['reported_by'] == c.people[1]['id']
    assert c.get('/house/api/week').json()['cleanup_items'][0]['cleanup_status'] == 'reported_washed'


def test_cleanup_not_dish_is_shared_exact_and_recorded_for_learning(house_client):  # noqa: F811
    c, state = house_client, house_client.app.state
    pan, bowl = late(c), late(c, kind='bowl')
    visit(c, [pan, bowl])
    oid = pan['id']
    state.media.save_snapshot(oid, jpeg('white'), 'Dish left unattended',
                              capture={'stage': 'leaving', 'box': BOX, 'box_kind': 'candidate_item'})
    base = f'/house/api/dishes/{oid}/verdict'
    body = {'verdict': 'not_dish'}
    assert c.post(base, json=body, headers={'Authorization': ''}).status_code == 401
    assert c.post(base, json=body).json() == body
    assert c.post(base, json=body).json() == body
    as_person(c, 1)
    data = c.get('/house/api/week').json()
    assert [d['id'] for d in data['cleanup_items']] == [bowl['id']]
    assert [d['id'] for d in data['dishes']] == [bowl['id']]
    assert data['verdicts'][0]['by']['id'] == c.people[0]['id']
    assert state.store.conn.execute('SELECT verdict FROM dish_reviews WHERE obligation_id=?', (oid,)).fetchone()[0] == 'not_dish'
    labels = state.store.conn.execute("""SELECT l.answer FROM learning_labels l JOIN learning_questions q ON q.id=l.question_id
        WHERE q.obligation_id=? AND l.source='house:verdict'""", (oid,)).fetchall()
    assert [r[0] for r in labels] == ['no']
    named = c.post('/house/api/visits/trip-one/name', json={'resident_id': c.people[1]['id']})
    assert named.is_success and named.json()['dish_ids'] == [bowl['id']]


def test_cleanup_requires_an_empty_spot_and_preserves_sink_items(store):
    from test_inventory import AREAS
    store.set_settings({'areas': AREAS})
    seen = utcnow() - timedelta(hours=2)
    moved = seen + timedelta(minutes=5)
    plate, cup, bowl = [store.create_obligation(None, [{'kind': k, 'quantity': 1}], at=seen, location=where, source='vision')
                        for k, where in [('plate', 'Counter'), ('cup', 'Counter'), ('bowl', 'Sink')]]
    store.note_gone(plate['id'], 'Counter', first_missing=moved, checked_at=moved + timedelta(seconds=20), area_id='counter')
    store.note_missing(cup['id'], 'Counter')
    store.note_gone(bowl['id'], 'Sink', first_missing=moved, checked_at=moved + timedelta(seconds=20), area_id='sink')
    before, after = seen + timedelta(minutes=59), seen + timedelta(hours=1)
    store.scan_deadlines(now=after)
    def status(now):
        return {i['id']: i['cleanup_status'] for i in house_cleanup.items(store, now)}
    assert status(before) == {i['id']: 'out' for i in (plate, cup, bowl)}
    assert status(after) == {plate['id']: 'verified_removed', bowl['id']: 'out'}
    assert cup['id'] in {i['id'] for i in house_cleanup.items(store, after, cup['id'])}
    assert store.obligation(bowl['id'])['lifecycle'] == 'open'
    assert status(seen + timedelta(hours=23))[bowl['id']] == 'out'
    unseen = seen + timedelta(hours=25)
    assert bowl['id'] not in status(unseen)
    assert [i['cleanup_status'] for i in house_cleanup.items(store, unseen, bowl['id'])] == ['out']
    store.record_seen(bowl['id'], unseen)
    assert status(unseen)[bowl['id']] == 'out'


def test_wash_report_half_points_survive_week_close(house_client):  # noqa: F811
    c, store = house_client, house_client.app.state.store
    owner = c.people[0]['id']
    now = utcnow()
    item = store.create_obligation(owner, [{'kind': 'cup', 'quantity': 1}], at=now - timedelta(hours=3))
    oid = item['id']
    store.record_seen(oid, now - timedelta(minutes=30))
    assert c.get('/house/api/week').json()['dishes'][0]['points'] == 0
    assert c.post(f'/house/api/dishes/{oid}/washed', json={}).is_success
    live = c.get('/house/api/week').json()
    assert live['dishes'][0]['points'] == live['standings'][0]['points'] == .5

    closes = parse_stamp(live['week']['closes_at'])
    league.close_weeks(store, now=closes)
    store.record_seen(oid, now + timedelta(hours=4))
    frozen = league.result(store, live['week']['start'], now=closes)
    assert frozen['standings'][0]['points'] == frozen['dishes'][0]['graded_points'] == .5


def handed(*args, **kwargs):
    stages = found(*args, **kwargs)
    stages['putting']['person_box'] = [.2, .2, .15, .6]
    return stages


def test_a_dish_shows_who_set_it_down_until_its_photos_are_gone(house_client):  # noqa: F811
    c, store = house_client, house_client.app.state.store
    item = late_dish(store, c.app.state.media)
    oid = item['id']
    url = f'/house/api/dishes/{oid}/put-down.jpg'
    assert c.get(url).status_code == 404
    assert c.app.state.runtime.proofs.run_once(handed) == oid

    def shown():
        week = c.get('/house/api/week').json()
        return [entry.get('put_down_at') for rows in (week['cleanup_items'], week['dishes']) for entry in rows if entry['id'] == oid]

    data = json.loads(store.conn.execute('SELECT data FROM proofs WHERE obligation_id=?', (oid,)).fetchone()[0])
    assert shown() and set(shown()) == {evidence_claims.at_iso(data['putting_at'])}
    assert c.get(url, headers={'Authorization': ''}).status_code == 401
    photo = c.get(url)
    assert photo.headers['cache-control'] == 'private, no-store'
    with Image.open(io.BytesIO(photo.content)) as image:
        assert image.format == 'JPEG'
    with store.conn:
        store.conn.execute("UPDATE proofs SET status='vetoed' WHERE obligation_id=?", (oid,))
    assert c.get(url).is_success

    (store.root / 'proofs' / str(oid) / 'putting.jpg').unlink()
    assert c.get(url).status_code == 404 and set(shown()) == {None}


def test_a_dish_marked_not_a_dish_stops_showing_who_set_it_down(house_client):  # noqa: F811
    c, store = house_client, house_client.app.state.store
    item = late_dish(store, c.app.state.media)
    assert c.app.state.runtime.proofs.run_once(handed) == item['id']
    url = f"/house/api/dishes/{item['id']}/put-down.jpg"
    assert c.get(url).is_success
    assert c.post(f"/house/api/dishes/{item['id']}/verdict", json={'verdict': 'not_dish'}).is_success
    assert c.get(url).status_code == 404


def test_claims_match_operator_frames_and_prioritize_a_use_and_late_pair(house_client):  # noqa: F811
    c, store = house_client, house_client.app.state.store
    proofs = c.app.state.runtime.proofs
    media = c.app.state.media
    item = late_dish(store, media)
    newer = late(c, kind='cup')
    media.save_snapshot(newer['id'], jpeg((20, 20, 20)), 'Person near this dish; handling is unverified')
    def arrival(*args, **kwargs):
        stages = found(*args, **kwargs)
        stages['left']['jpeg'] = jpeg((90, 90, 90))
        return stages

    assert proofs.run_once(arrival) == item['id']
    oid = item['id']
    pictures = [jpeg((89, 89, 89)), jpeg((91, 91, 91))]
    times = []

    def moments(box, start, end):
        times.extend((start + 10.25, start + 20.5))
        return [{'at': at, 'person_box': BOX, 'track': (1, 1, 0), 'item_span': [start, end], 'jpeg': picture}
                for at, picture in zip(times, pictures)]

    [review] = proof_review.review(store.root, store, FakeJudge(using=[0.97, 0.99]), moments)
    assert review['status'] == 'ready'
    board = c.get('/house/api/week', params={'include_guess': False}).json()
    answerable = f'dish-{oid}'
    assert board['answerable_visit_id'] == answerable
    assert board['visits'][0]['id'] == answerable and board['visits'][0]['answerability'] == 3
    reviewed = board['visits'][0]
    observations = [observation for observation in reviewed['claims'] if observation['kind'] == 'use']
    assert reviewed['dishes'][0]['claims'] == reviewed['claims']
    assert reviewed['dishes'][0]['verified_proof'] is True
    url = f'/house/api/dishes/{oid}/proof.jpg'
    assert c.get(url, headers={'Authorization': ''}).status_code == 401
    assert c.get(f"/house/api/dishes/{newer['id']}/proof.jpg").status_code == 404
    widths = []
    heights = []
    for mode in ('pair', 'collage'):
        delivered = c.get(url, params={'view': mode}, headers={'Origin': 'https://highest-house.example'})
        assert delivered.status_code == 200
        assert delivered.headers['content-type'] == 'image/jpeg'
        assert delivered.headers['cache-control'] == 'private, no-store'
        assert delivered.headers['access-control-allow-origin'] == 'https://highest-house.example'
        assert delivered.headers['content-disposition'] == f'inline; filename="dish-{oid}-proof.jpg"'
        with Image.open(io.BytesIO(delivered.content)) as image:
            assert image.format == 'JPEG'
            widths.append(image.width)
            heights.append(image.height)
            image.verify()
    assert widths == [1080, 1080] and heights[1] > heights[0]
    saved = store.conn.execute('SELECT data FROM proofs WHERE obligation_id=?', (oid,)).fetchone()[0]
    actual = json.loads(saved)
    for rejected in (
        actual | {'late_box': None},
        actual | {'review': {'passed': True}},
        actual | {'late_at': parse_stamp(item['due_at']).timestamp() - 1},
        actual | {'using_at': [actual['late_at'] - 20, actual['late_at'] - 5]},
    ):
        with store.conn:
            store.conn.execute('UPDATE proofs SET data=? WHERE obligation_id=?', (json.dumps(rejected), oid))
        assert c.get(url).status_code == 404
        assert not next(d for d in c.get('/house/api/week').json()['dishes'] if d['id'] == oid)['verified_proof']
    with store.conn:
        store.conn.execute('UPDATE proofs SET data=? WHERE obligation_id=?', (saved, oid))
    assert len(observations) == 2
    for i, observation in enumerate(observations):
        assert observation['dish_id'] == oid
        assert parse_stamp(observation['at']).timestamp() == times[i]
        assert parse_stamp(observation['at']) - parse_stamp(observation['footage_at']) == timedelta(seconds=5)
        assert c.get(route(observation['image_url'])).content == pictures[i]
    assert c.get(route(observations[0]['image_url']).replace('/using1?', '/using2?')).status_code == 403
    no_proof = next(v for v in board['visits'] if v['id'] == f"dish-{newer['id']}")
    assert not any(k['kind'] == 'use' for k in no_proof['claims'])
    assert c.get(f'/api/proofs/{oid}/image').status_code == 401
    operator(c)
    operator_proofs = c.get('/api/proofs?ready_only=true').json()['items']
    frames = [k for k in operator_proofs[0]['claims'] if k['kind'] == 'use']
    assert [k['at'] for k in frames] == [k['at'] for k in observations]
    assert c.get(frames[0]['image_url']).content == pictures[0]
    assert c.get(f'/api/proofs/{oid}/image').headers['content-type'] == 'image/jpeg'
    (store.root / 'proofs' / str(oid) / 'using1.jpg').unlink()
    (store.root / 'proofs' / str(oid) / 'using2.jpg').unlink()
    assert c.get('/house/api/week').json()['answerable_visit_id'] is None
    assert c.get(route(observations[0]['image_url'])).status_code == 404
    assert c.get(url).status_code == 404


def test_compact_week_embeds_identity_and_sends_each_dish_once(house_client):  # noqa: F811
    c = house_client
    pan, bowl = late(c), late(c, kind='bowl')
    stored_visit(c, [pan, bowl])
    full = c.get('/house/api/week', params={'include_guess': False}).json()
    result = c.get('/house/api/week', params={'include_guess': False, 'compact': True})
    assert result.status_code == 200
    compact = result.json()
    assert compact.pop('me') == c.get('/house/api/me').json()
    assert 'dishes' not in compact and all('claims' not in visit for visit in compact['visits'])
    assert [d['id'] for v in compact['visits'] for d in v['dishes']] == [pan['id'], bowl['id']]
    assert all('photo_width' not in d for v in compact['visits'] for d in v['dishes'])
    for key in ('clear_count', 'unreviewed_count', 'unnamed_count', 'standings', 'cleanup_items'):
        assert compact[key] == full[key]


@pytest.mark.parametrize('hours', [0, 12, 24])
def test_worker_review_surfaces_without_arrival_in_deadline_week(house_client, monkeypatch, hours):  # noqa: F811
    c = house_client
    store, media, worker = c.app.state.store, c.app.state.media, c.app.state.runtime.proofs
    start = league.week_bounds()['start']
    now = league.week_times(league.week_bounds(start))[0] + timedelta(days=6, hours=15)
    for module in (evidence_claims, house, league, proofs, proof_review, store_clock, test_proofs):
        monkeypatch.setattr(module, 'utcnow', lambda: now)
    league.start_week(store, now=now)
    item = late_dish(store, media)
    oid = item['id']
    def arrival(*args, **kwargs):
        stages = found(*args, **kwargs)
        stages['left']['jpeg'] = jpeg((90, 90, 90))
        return stages

    assert worker.run_once(arrival) == oid
    now += timedelta(hours=hours)
    week_url = '/house/api/week'
    selected = {'start': start, 'compact': True}
    old = c.get(week_url, params=selected).json()
    assert old['week']['closed'] == (hours == 24)
    assert old['visits'][0]['dishes'][0]['verified_proof'] is False
    frozen = store.conn.execute('SELECT snapshot FROM league_weeks WHERE start=?', (start,)).fetchone()

    def moments(box, start, end):
        return [{'at': start + delay, 'person_box': BOX, 'track': (1, 1, 0), 'item_span': [start, end],
                 'jpeg': jpeg((color, color, color))}
                for delay, color in ((10.25, 89), (20.5, 91))]

    assert proof_review.review(store.root, store, FakeJudge(using=[0.97, 0.99]), moments)[0]['status'] == 'ready'
    after = c.get(week_url, params=selected).json()
    [case] = after['visits']
    [dish] = case['dishes']
    assert case['id'] == f'dish-{oid}' and not case['arrival_seen']
    assert dish['verified_proof'] and case['evidence'] == 'strong' and dish['resident'] is None
    assert after['standings'] == old['standings'] and after['pick'] == old['pick']
    assert all(row['points'] == 0 for row in after['standings'])
    assert store.conn.execute('SELECT snapshot FROM league_weeks WHERE start=?', (start,)).fetchone() == frozen
    verified_use = next(claim for claim in dish['claims'] if claim.get('panel') == 'using1')
    assert c.get(route(verified_use['image_url'])).content == jpeg((89, 89, 89))
    endpoint = f'/house/api/dishes/{oid}/proof.jpg'
    assert c.get(endpoint).is_success
    assert c.get(endpoint, headers={'Authorization': ''}).status_code == 401
    if hours:
        assert c.get(week_url).json()['recent_proof'] == {
            'id': oid, 'start': start, 'title': dish['title'], 'location': dish['location'],
        }
    else:
        assert after['answerable_visit_id'] == case['id']
    if hours == 24:
        with store.conn:
            store.conn.execute('INSERT INTO house_hidden_visits(resident_id,visit_id) VALUES(?,?)',
                               (c.people[0]['id'], case['id']))
        assert c.get(week_url).json()['recent_proof'] is None
        assert c.get(endpoint).status_code == 404


def test_arrival_only_case_has_no_suggestion_even_with_calibrated_identity(house_client, monkeypatch):  # noqa: F811
    c, store = house_client, house_client.app.state.store
    item = late(c)
    stored_visit(c, [item], visit_id='guess-case')
    monkeypatch.setattr(store, 'identity_display_gate', lambda: {'active': True, 'threshold': .5})
    monkeypatch.setattr(house_visits, 'identity_capture', lambda *args: {
        'identity': {'cues': {}}, 'created_at': stamp(), 'obligation_id': item['id']})
    monkeypatch.setattr(store, 'suggest_identity',
                        lambda *args, **kwargs: (c.people[1]['id'], .99, [], {'basis': 'Appearance'}))
    evidence = c.get('/house/api/week', params={'include_guess': False}).json()['visits'][0]
    assert evidence['guess'] is None
    url = '/house/api/visits/guess-case/guess'
    assert c.get(url, headers={'Authorization': ''}).status_code == 401
    assert c.get(url).json() == {'guess': None}


def test_case_learning_counts_offer_display_and_answer_separately(house_client):  # noqa: F811
    c, store, media = house_client, house_client.app.state.store, house_client.app.state.media
    item = late(c)
    media.save_snapshot(item['id'], jpeg((20, 20, 20)), 'Dish left unattended',
                        at=utcnow() - timedelta(minutes=5), capture={'box': BOX})
    media.save_snapshot(item['id'], jpeg((20, 20, 21)), 'Matching dish still visible after the deadline',
                        at=utcnow(), capture={'box': BOX})
    visit_id = f"dish-{item['id']}"
    path = f'/house/api/visits/{visit_id}'
    assert c.post(path + '/learning-prompt', json={}).json()['question'] is None
    assert c.post(path + '/verdict', json={'verdict': 'cant_tell'}).status_code == 200
    offered = c.post(path + '/learning-prompt', json={}).json()
    question = offered['question']
    assert question['task'] == 'same' and question['other_image_url']
    assert c.post(path + '/learning-prompt', json={}).json()['question']['id'] == question['id']
    assert c.get(route(question['other_image_url'])).status_code == 200
    operator(c)
    overview = '/api/learning'
    assert c.get(overview).json()['case_feedback'] == {'offered': 1, 'displayed': 0, 'answered': 0}
    learning_url = f"/house/api/learning/{question['id']}"
    context = {'visit_id': visit_id}
    assert c.post(learning_url + '/answer', json=context | {'answer': 'same'}).status_code == 409
    assert c.post(learning_url + '/answer', json={'answer': 'same'}).status_code == 400
    as_person(c, 1)
    assert c.post(learning_url + '/displayed', json=context).status_code == 404
    assert c.post(learning_url + '/answer', json=context | {'answer': 'same'}).status_code == 404
    as_person(c, 0)
    assert c.post(learning_url + '/displayed', json=context).status_code == 200
    assert c.post(learning_url + '/displayed', json=context).status_code == 200
    assert c.get(overview).json()['case_feedback'] == {'offered': 1, 'displayed': 1, 'answered': 0}
    saved = c.post(learning_url + '/answer', json=context | {'answer': 'same'})
    assert saved.status_code == 200 and saved.json()['state'] == 'pending'
    assert c.post(learning_url + '/answer', json=context | {'answer': 'same'}).json() == saved.json()
    assert c.post(learning_url + '/answer', json=context | {'answer': 'different'}).status_code == 409
    assert c.get(overview).json()['case_feedback'] == {'offered': 1, 'displayed': 1, 'answered': 1}
    assert not learning.truth(store)

    as_person(c, 1)
    assert c.post(path + '/verdict', json={'verdict': 'cant_tell'}).status_code == 200
    assert c.post(path + '/learning-prompt', json={}).json()['question']['id'] == question['id']
    assert c.post(learning_url + '/displayed', json=context).status_code == 200
    assert c.post(learning_url + '/answer', json=context | {'answer': 'same'}).json()['state'] == 'trusted'
    assert c.get(overview).json()['case_feedback'] == {'offered': 2, 'displayed': 2, 'answered': 2}
    assert c.get(overview).json()['case_consensus'] == {'pending': 0, 'trusted': 1, 'conflict': 0}
    assert len(learning.truth(store)) == 1
    assert all(r['points'] == 0 for r in c.get('/house/api/week').json()['standings'])


def test_closed_week_blocks_split_cleanup_and_case_writes(house_client, monkeypatch):  # noqa: F811
    c, store, media = house_client, house_client.app.state.store, house_client.app.state.media
    a, b = late(c), late(c, kind='bowl')
    visit(c, [a, b])
    media.save_snapshot(a['id'], jpeg((20, 20, 20)), 'Dish left unattended', capture={'box': BOX})
    path = '/house/api/visits/trip-one'
    initial = c.get('/house/api/week').json()
    assert c.post(path + '/verdict', json={'verdict': 'cant_tell'}).status_code == 200
    qid = c.post(path + '/learning-prompt', json={}).json()['question']['id']
    freeze = parse_stamp(initial['week']['closes_at']) + timedelta(hours=1)
    league.close_weeks(store, now=freeze)
    monkeypatch.setattr(league, 'utcnow', lambda: freeze)
    before = store.conn.execute('SELECT snapshot FROM league_weeks WHERE start=?', (initial['week']['start'],)).fetchone()[0]
    assert c.post(path + '/split', json={'items': [split_item(a, c.people[0])]}).status_code == 409
    assert c.post(f"/house/api/dishes/{a['id']}/washed", json={}).status_code == 409
    assert c.post(path + '/learning-prompt', json={}).status_code == 409
    assert c.post(f'/house/api/learning/{qid}/displayed', json={'visit_id': 'trip-one'}).status_code == 409
    assert c.post(f'/house/api/learning/{qid}/answer',
                  json={'visit_id': 'trip-one', 'answer': 'yes'}).status_code == 409
    assert store.conn.execute('SELECT snapshot FROM league_weeks WHERE start=?', (initial['week']['start'],)).fetchone()[0] == before
