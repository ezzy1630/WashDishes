import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient

from wash_dishes import house_auth, league
from wash_dishes.app import create_app
from wash_dishes.config import Config
from wash_dishes.store import parse_stamp, stamp, utcnow


@pytest.fixture
def house_client(tmp_path, monkeypatch):
    monkeypatch.setenv('SUPABASE_URL', 'https://auth.example')
    monkeypatch.setenv('HOUSE_SITE_ORIGIN', 'https://highest-house.example')
    monkeypatch.setenv('HOUSE_PUBLIC_ORIGIN', 'https://dishwatch.example')
    monkeypatch.setenv('SUPABASE_SECRET_KEY', 'sb_secret_fake')
    monkeypatch.setenv('SUPABASE_JWT_SECRET', 'h' * 40)
    # Every auth request in this file either uses this fake JWKS or an explicit fake admin.
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key())) | {'kid': 'test-ec', 'alg': 'ES256'}
    app = create_app(Config(tmp_path / 'house', password='operator', workers=False))
    monkeypatch.setattr(app.state.house.verifier, 'fetch_jwks', lambda: {'keys': [jwk]})
    store = app.state.store
    people = [store.add_resident(name) for name in ('Alex', 'Bo', 'Casey')]
    with store.lock, store.conn:
        for i, person in enumerate(people):
            store.conn.execute('UPDATE residents SET auth_user_id=? WHERE id=?', (f'user-{i}', person['id']))

    def token(index=0, **claims):
        payload = {'sub': f'user-{index}', 'iss': 'https://auth.example/auth/v1', 'aud': 'authenticated', 'exp': int(time.time()) + 3600}
        return jwt.encode(payload | claims, key, algorithm='ES256', headers={'kid': 'test-ec'})

    with TestClient(app) as client:
        client.headers['Authorization'] = f'Bearer {token()}'
        client.people = people
        client.token = token
        yield client


def late(client, *, owner=None, quantity=1, kind='pan', verified=True):
    store = client.app.state.store
    item = store.create_obligation(owner, [{'kind': kind, 'quantity': quantity}], at=utcnow() - timedelta(hours=7))
    with store.lock, store.conn:
        store.conn.execute('UPDATE obligations SET due_at=?,last_seen_at=?,overdue_verified=? WHERE id=?',
                           (stamp(utcnow() - timedelta(minutes=1)), stamp(), int(verified), item['id']))
    return store.obligation(item['id'])


def as_person(client, index):
    client.headers['Authorization'] = 'Bearer ' + client.token(index)


def operator(client):
    result = client.post('/api/login', json={'password': 'operator'})
    assert result.status_code == 200
    client.headers['X-CSRF-Token'] = result.json()['csrf_token']


def test_start_week_survives_rules_patch_and_bounds_both_week_views(house_client, monkeypatch):
    client, store = house_client, house_client.app.state.store
    now = utcnow()
    monkeypatch.setattr(league, 'utcnow', lambda: now)
    beginning = league.week_bounds(now=now)['start']
    prior = league.week_bounds(now=now - timedelta(weeks=2))
    item = late(client)
    with store.conn:
        store.conn.execute('UPDATE obligations SET due_at=? WHERE id=?', (stamp(now - timedelta(weeks=2)), item['id']))
        # A buggy legacy snapshot must neither appear nor lock an ordinary record.
        store.conn.execute('INSERT INTO league_weeks VALUES(?,?,?,?,?)',
                           (prior['start'], prior['end'], prior['closes_at'], stamp(now), '{}'))
    operator(client)
    for endpoint in ('/house/api/week', '/api/league/week'):
        data = client.get(endpoint).json()
        assert data['start_week'] == beginning
        assert data['weeks'] == [{'start': beginning, 'closed': False, 'pick_name': None}]
        response = client.get(endpoint, params={'start': prior['start']})
        assert response.status_code == 400 and 'before the league started' in response.json()['detail']
    assert client.get('/api/league/share', params={'start': prior['start']}).status_code == 400
    for endpoint in ('/house/api', '/api/league'):
        response = client.post(f"{endpoint}/dishes/{item['id']}/name", json={'resident_id': client.people[0]['id']})
        assert response.status_code == 400 and 'before the league started' in response.json()['detail']
    store.add_evidence(item['id'], 'pre-start-photo', 'before.jpg', 'snapshot', 'Old dish', at=now)
    evidence = dict(store.conn.execute("SELECT * FROM evidence WHERE id='pre-start-photo'").fetchone())
    url = client.app.state.house.signed_url(evidence)
    assert client.get(urlsplit(url).path + '?' + urlsplit(url).query).status_code == 404
    monkeypatch.setattr(league, 'utcnow', lambda: now + timedelta(weeks=1))
    assert client.patch('/api/league/rules', json={'min_points': 10}).status_code == 200
    assert client.get('/api/league/config').json()['start_week'] == beginning
    assert league.start_week(store) == beginning
    assert league.rules(store)['min_points'] == 10
    # Validation prevents an operator PATCH from replacing the persisted boundary.
    assert client.patch('/api/league/rules', json={'start_week': prior['start']}).status_code == 422
    response = client.post(f"/api/obligations/{item['id']}/action", json={
        'action': 'confirm', 'resident_id': client.people[0]['id']})
    assert response.status_code == 200, response.text
    assert response.json()['resident_id'] == client.people[0]['id']


def test_auth_valid_ec_and_subject_mapping(house_client):
    client = house_client
    assert client.get('/house/api/me').json() == {'resident': {'id': client.people[0]['id'], 'name': 'Alex'}, 'house': 'Highest House'}
    assert client.get('/api/dashboard').status_code == 401
    client.headers.pop('Authorization')
    assert client.get('/house/api/me').status_code == 401
    as_person(client, 9)
    assert client.get('/house/api/me').status_code == 403
    as_person(client, 0)
    client.app.state.store.archive_resident(client.people[0]['id'])
    assert client.get('/house/api/me').status_code == 403


@pytest.mark.parametrize('claims', [
    {'exp': int(time.time()) - 10}, {'aud': 'anon'}, {'iss': 'https://wrong.example/auth/v1'}, {'sub': ''},
])
def test_jwt_rejects_expired_wrong_aud_issuer_and_subject(house_client, claims):
    client = house_client
    client.headers['Authorization'] = 'Bearer ' + client.token(**claims)
    assert client.get('/house/api/me').status_code == 401


def test_rsa_hs_key_confusion_signature_and_jwks_cache(house_client, monkeypatch):
    client, verifier = house_client, house_client.app.state.house.verifier
    assert client.get('/house/api/me').status_code == 200
    # A cached EC key is enough: a network outage cannot break valid cached tokens.
    monkeypatch.setattr(verifier, 'fetch_jwks', lambda: pytest.fail('Unnecessary JWKS request'))
    assert client.get('/house/api/me').status_code == 200
    payload = jwt.decode(client.token(), options={'verify_signature': False})
    client.headers['Authorization'] = 'Bearer ' + jwt.encode(payload, 'wrong-key' * 8, algorithm='HS256')
    assert client.get('/house/api/me').status_code == 401
    client.headers['Authorization'] = 'Bearer ' + jwt.encode(payload, 'h' * 40, algorithm='HS256')
    assert client.get('/house/api/me').status_code == 200
    client.headers['Authorization'] = 'Bearer ' + jwt.encode(payload, '', algorithm='none')
    assert client.get('/house/api/me').status_code == 401
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())) | {'kid': 'rsa', 'alg': 'RS256'}
    verifier.keys = []
    verifier.attempted_at = None
    monkeypatch.setattr(verifier, 'fetch_jwks', lambda: {'keys': [jwk]})
    client.headers['Authorization'] = 'Bearer ' + jwt.encode(payload, key, algorithm='RS256', headers={'kid': 'rsa'})
    assert client.get('/house/api/me').status_code == 200
    wrong = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    client.headers['Authorization'] = 'Bearer ' + jwt.encode(payload, wrong, algorithm='RS256', headers={'kid': 'rsa'})
    assert client.get('/house/api/me').status_code == 401


def test_tunnel_cannot_reach_private_paths_even_with_operator_session(house_client):
    client = house_client
    operator(client)
    for path in ('/', '/static/app.js', '/api/health', '/api/dashboard', '/api/live/video', '/me', '/house', '/household/api/me'):
        assert client.get(path, headers={'Cf-Connecting-IP': '192.0.2.1'}).status_code == 403
    assert client.get('/house/api/me', headers={'Cf-Connecting-IP': '192.0.2.1'}).status_code == 200
    assert client.get('/api/dashboard').status_code == 200


def test_cors_allowed_only_house_origin_and_operator_csrf_stays_intact(house_client):
    client = house_client
    headers = {'Origin': 'https://highest-house.example', 'Sec-Fetch-Site': 'cross-site'}
    response = client.get('/house/api/week', headers=headers)
    assert response.status_code == 200
    assert response.headers['access-control-allow-origin'] == headers['Origin']
    assert 'access-control-allow-credentials' not in response.headers
    preflight = client.options('/house/api/dishes/1/name', headers=headers | {
        'Access-Control-Request-Method': 'POST', 'Access-Control-Request-Headers': 'authorization, content-type'})
    assert preflight.status_code == 204
    assert client.get('/house/api/week', headers={'Origin': 'https://evil.example'}).status_code == 403
    item = late(client)
    assert client.post(f"/house/api/dishes/{item['id']}/name", json={'resident_id': client.people[0]['id']}, headers=headers).status_code == 200
    operator(client)
    assert client.post('/api/residents', json={'name': 'New'}, headers=headers).status_code == 403
    client.headers.pop('X-CSRF-Token')
    assert client.post('/api/league/duty', json={'resident_id': None}).status_code == 403


def test_naming_disputing_settling_permissions_and_history(house_client):
    client = house_client
    item = late(client, quantity=2)
    path = f"/house/api/dishes/{item['id']}"
    board = client.get('/house/api/week').json()
    assert board['unnamed_count'] == 1 and board['dishes'][0]['can_name']
    assert [p['points'] for p in board['standings']] == [0, 0, 0]
    named = client.post(path + '/name', json={'resident_id': client.people[1]['id']}).json()
    assert named['resident']['name'] == 'Bo' and named['named_by']['name'] == 'Alex' and named['named_at']
    assert not named['can_name'] and not named['can_dispute']
    assert client.post(path + '/name', json={'resident_id': client.people[2]['id']}).status_code == 409
    assert client.post(path + '/dispute', json={}).status_code == 403
    as_person(client, 1)
    assert client.get('/house/api/week').json()['dishes'][0]['can_dispute']
    disputed = client.post(path + '/dispute', json={'note': 'Not my pan'}).json()
    assert disputed['points'] == 0 and disputed['dispute']['state'] == 'open'
    assert sum(p['points'] for p in client.get('/house/api/week').json()['standings']) == 0
    assert client.post(path + '/settle', json={'decision': 'them'}).status_code == 403
    as_person(client, 0)
    assert not client.get('/house/api/week').json()['dishes'][0]['can_settle']
    assert client.post(path + '/settle', json={'decision': 'them'}).status_code == 403
    as_person(client, 2)
    assert client.get('/house/api/week').json()['dishes'][0]['can_settle']
    upheld = client.post(path + '/settle', json={'decision': 'them'}).json()
    assert upheld['resident']['name'] == 'Bo' and upheld['points'] == 4
    assert upheld['dispute']['settled_by']['name'] == 'Casey'
    as_person(client, 1)
    assert client.post(path + '/dispute', json={}).status_code == 200
    as_person(client, 2)
    overturned = client.post(path + '/settle', json={'decision': 'not_them'}).json()
    assert overturned['resident'] is None and overturned['can_name'] and overturned['named_by'] is None
    assert overturned['dispute']['state'] == 'overturned'
    assert client.post(path + '/name', json={'resident_id': client.people[2]['id']}).status_code == 200
    events = client.app.state.store.obligation(item['id'])['events']
    assert sum(e['event'] == 'house_dispute_settled' for e in events) == 2


def test_operator_settlement_closed_week_errors_rate_and_invalid_payloads(house_client):
    client = house_client
    league.close_weeks(client.app.state.store, now=utcnow() - timedelta(weeks=2))
    item = late(client, owner=client.people[0]['id'])
    path = f"/house/api/dishes/{item['id']}"
    assert client.post(path + '/dispute', json={}).status_code == 200
    operator(client)
    assert client.post(f"/api/league/dishes/{item['id']}/settle", json={'decision': 'not_them'}).status_code == 200
    assert client.post(path + '/name', json={'resident_id': 'bad'}).status_code == 400
    assert client.post(path + '/name', json={'resident_id': 99999}).status_code == 400
    assert client.post('/house/api/dishes/99999/name', json={'resident_id': 1}).status_code == 404
    assert client.get('/house/api/week?start=2025-11-04').status_code == 400
    assert client.post(path + '/settle', json={'decision': 'bogus'}).status_code == 400
    store = client.app.state.store
    with store.lock, store.conn:
        old = utcnow() - timedelta(weeks=2)
        store.conn.execute('UPDATE obligations SET due_at=?,created_at=? WHERE id=?', (stamp(old), stamp(old - timedelta(hours=2)), item['id']))
    response = client.post(path + '/name', json={'resident_id': 1})
    assert response.status_code == 409 and 'closed' in response.json()['detail']
    # Rate limiting applies per account, even for rejected writes.
    codes = [client.post('/house/api/dishes/99999/name', json={'resident_id': 1}).status_code for _ in range(25)]
    assert 429 in codes


def test_signed_media_is_scoped_expiring_private_and_not_video(house_client):
    client, store = house_client, house_client.app.state.store
    item = late(client)
    media = client.app.state.media
    one = media.save_snapshot(item['id'], b'\xff\xd8synthetic\xff\xd9', 'Dish left unattended')
    two = media.save_snapshot(item['id'], b'\xff\xd8synthetic2\xff\xd9', 'Another photo')
    url = client.get('/house/api/week').json()['dishes'][0]['photo_url']
    assert url.startswith('https://dishwatch.example/house/media/')
    path = urlsplit(url).path + '?' + urlsplit(url).query
    client.headers.pop('Authorization')
    response = client.get(path, headers={'Cf-Connecting-IP': '192.0.2.1'})
    assert response.status_code == 200 and response.content.startswith(b'\xff\xd8')
    assert response.headers['cache-control'] == 'private, no-store'
    assert client.get(path.replace(one, two)).status_code == 403
    assert client.get(path.replace('sig=', 'sig=x')).status_code == 403
    from urllib.parse import parse_qs
    expiry = int(parse_qs(urlsplit(url).query)['exp'][0])
    assert client.get(path.replace(str(expiry), str(int(time.time()) - 1))).status_code == 403
    store.action(item['id'], 'dismiss', note='Not a dish')
    assert client.get(path).status_code == 404
    other = store.create_obligation(None, [{'kind': 'cup', 'quantity': 1}])
    unrelated = media.save_snapshot(other['id'], b'\xff\xd8synthetic\xff\xd9', 'Not late')
    signed = client.app.state.house.signed_url(store.evidence(unrelated))
    assert client.get(signed).status_code == 404
    store.add_evidence(other['id'], 'video', 'video.mp4', 'clip', 'Private clip')
    signed = client.app.state.house.signed_url(store.evidence('video'))
    assert client.get(signed).status_code == 404


def test_join_one_time_reset_expiry_hashed_tokens_and_admin_payload(house_client, monkeypatch):
    client, store = house_client, house_client.app.state.store
    operator(client)
    new = store.add_resident('New Person')
    calls = []
    def admin(url, **kwargs):
        calls.append((url, kwargs))
        return {'id': 'new-auth-id'}
    monkeypatch.setattr(house_auth, 'request_json', admin)
    link = client.post(f"/api/league/residents/{new['id']}/join-link", json={}).json()
    token = link['url'].split('#')[1]
    assert token not in json.dumps([dict(r) for r in store.conn.execute('SELECT * FROM house_join_tokens')])
    assert client.post('/house/api/join', json={'token': token, 'password': 'short'}).status_code == 400
    response = client.post('/house/api/join', json={'token': token, 'password': 'test-password'})
    assert response.status_code == 200 and response.json() == {'login': 'new-person'}
    url, request = calls[-1]
    assert url == 'https://auth.example/auth/v1/admin/users' and request['method'] == 'POST'
    assert request['headers'] == {'apikey': 'sb_secret_fake'}
    assert request['body'] == {'email': 'new-person@highest-house.ezzyrappeport.com', 'email_confirm': True, 'password': 'test-password'}
    assert client.post('/house/api/join', json={'token': token, 'password': 'test-password'}).status_code == 400
    assert client.get('/house/api/login-names').status_code == 404
    reset = client.post(f"/api/league/residents/{new['id']}/join-link", json={}).json()['url'].split('#')[1]
    assert client.post('/house/api/join', json={'token': reset, 'password': 'new-password'}).status_code == 200
    assert calls[-1][0].endswith('/admin/users/new-auth-id') and calls[-1][1]['method'] == 'PUT'
    assert calls[-1][1]['body'] == {'password': 'new-password'}
    event_text = json.dumps(store.activity())
    assert 'test-password' not in event_text and token not in event_text and reset not in event_text
    assert 'sb_secret_fake' not in client.get('/api/dashboard').text


def test_join_expired_revoked_and_failed_upstream_retry(house_client, monkeypatch):
    client, store = house_client, house_client.app.state.store
    operator(client)
    new = store.add_resident('Retry')
    def link():
        return client.post(f"/api/league/residents/{new['id']}/join-link", json={}).json()['url'].split('#')[1]
    original, token = link(), link()
    assert client.post('/house/api/join', json={'token': original, 'password': 'a-password'}).status_code == 400
    def fail(*args, **kwargs):
        raise OSError('private upstream error')
    monkeypatch.setattr(house_auth, 'request_json', fail)
    result = client.post('/house/api/join', json={'token': token, 'password': 'a-password'})
    assert result.status_code == 503 and 'private upstream' not in result.text
    assert store.conn.execute('SELECT used_at FROM house_join_tokens WHERE resident_id=?', (new['id'],)).fetchone()[0] is None
    with store.lock, store.conn:
        store.conn.execute('UPDATE house_join_tokens SET expires_at=? WHERE resident_id=?', (stamp(utcnow() - timedelta(seconds=1)), new['id']))
    assert client.post('/house/api/join', json={'token': token, 'password': 'a-password'}).status_code == 400


def visit(client, items, visit_id='trip-one'):
    media, store = client.app.state.media, client.app.state.store
    eid = media.save_snapshot(items[0]['id'], b'\xff\xd8synthetic filmstrip\xff\xd9', 'arrival',
        capture={'visit_id': visit_id, 'obligation_ids': [d['id'] for d in items], 'frames': []})
    with store.lock, store.conn:
        store.conn.execute("UPDATE evidence SET kind='filmstrip' WHERE id=?", (eid,))
    return eid


def test_visit_grouping_guess_atomic_naming_disputing_and_settling(house_client):
    client, store = house_client, house_client.app.state.store
    pan, bowls, single = late(client), late(client, quantity=2, kind='bowl'), late(client, kind='cup')
    eid = visit(client, [pan, bowls])
    for item in (pan, bowls):
        store.set_suggestion(item['id'], client.people[1]['id'], 0.8, {'basis': 'same outfit as the earlier visit'})
    board = client.get('/house/api/week').json()
    grouped = next(v for v in board['visits'] if v['id'] == 'trip-one')
    assert grouped['title'] == 'Pan and 2 bowls'
    assert grouped['dish_ids'] == [pan['id'], bowls['id']] and grouped['points'] == 4
    assert grouped['guess'] is None  # A stored score has not earned held-out display.
    assert grouped['resident'] is None and sum(r['points'] for r in board['standings']) == 0
    assert eid in grouped['filmstrip_url']
    assert any(v['id'] == f"dish-{single['id']}" for v in board['visits'])
    path = '/house/api/visits/trip-one'
    response = client.post(path + '/name', json={'resident_id': client.people[1]['id']})
    assert response.status_code == 200, response.text
    named = response.json()
    assert named['resident']['name'] == 'Bo' and named['named_by']['name'] == 'Alex' and named['named_at']
    assert client.get('/house/api/week').json()['standings'][0]['points'] == 4
    as_person(client, 1)
    disputed = client.post(path + '/dispute', json={'note': 'Not my trip'})
    assert disputed.status_code == 200, disputed.text
    assert disputed.json()['points'] == 0
    as_person(client, 0)
    assert client.post(path + '/settle', json={'decision': 'not_them'}).status_code == 403
    as_person(client, 2)
    overturned = client.post(path + '/settle', json={'decision': 'not_them'})
    assert overturned.status_code == 200 and overturned.json()['resident'] is None
    assert all(store.obligation(i['id'])['resident_id'] is None for i in (pan, bowls))
    # The original dish endpoint retains its response shape and follows the visit unit too.
    result = client.post(f"/house/api/dishes/{pan['id']}/name", json={'resident_id': client.people[2]['id']})
    assert result.status_code == 200 and result.json()['id'] == pan['id']
    assert all(store.obligation(i['id'])['resident_id'] == client.people[2]['id'] for i in (pan, bowls))
    assert client.post(f"/house/api/visits/dish-{pan['id']}/name", json={'resident_id': 1}).status_code == 409


def test_visit_failure_rolls_back_every_member_and_audit_events(house_client):
    client, store = house_client, house_client.app.state.store
    first, second = late(client), late(client, owner=client.people[1]['id'])
    visit(client, [first, second])
    league.close_weeks(store)
    event = store.latest_event_id()
    response = client.post('/house/api/visits/trip-one/name', json={'resident_id': client.people[0]['id']})
    assert response.status_code == 409
    assert store.obligation(first['id'])['resident_id'] is None
    assert store.obligation(second['id'])['resident_id'] == client.people[1]['id']
    assert store.latest_event_id() == event


def test_visit_shared_filmstrip_visible_only_while_a_member_is_visible(house_client):
    client, store = house_client, house_client.app.state.store
    first, second = late(client), late(client)
    eid = visit(client, [first, second])
    store.action(first['id'], 'dismiss', note='Not a dish')
    board = client.get('/house/api/week').json()
    group = board['visits'][0]
    assert group['dish_ids'] == [second['id']] and not group['can_name']
    assert client.get(group['filmstrip_url']).status_code == 200
    store.action(second['id'], 'dismiss', note='Not a dish')
    assert client.get(client.app.state.house.signed_url(store.evidence(eid))).status_code == 404


@pytest.mark.parametrize('verdict', ['not_dish', 'clean'])
def test_visit_verdict_excludes_everyone_is_attributed_and_operator_can_undo(house_client, verdict):
    client, store = house_client, house_client.app.state.store
    first, second = late(client, owner=client.people[0]['id']), late(client, owner=client.people[0]['id'], kind='bowl')
    visit(client, [first, second])
    assert client.get('/house/api/week').json()['standings'][0]['points'] == 3
    refused = client.post('/house/api/visits/trip-one/verdict', json={'verdict': verdict})
    assert refused.status_code == 409
    assert sum(r['points'] for r in client.get('/house/api/week').json()['standings']) == 3
    operator(client)
    result = client.post('/api/league/visits/trip-one/verdict', json={'verdict': verdict})
    assert result.status_code == 200, result.text
    assert result.json()['verdict'] == {'kind': verdict, 'by': None, 'at': result.json()['verdict']['at'], 'of_visit_id': None}
    as_person(client, 1)
    board = client.get('/house/api/week').json()
    assert board['visits'] == [] and board['dishes'] == [] and board['unreviewed_count'] == 0
    assert sum(r['points'] for r in board['standings']) == 0
    assert board['verdicts'][0]['kind'] == verdict and board['verdicts'][0]['by'] is None
    operator(client)
    assert client.post('/api/league/visits/trip-one/undo-verdict', json={}).status_code == 200
    assert len(client.get('/house/api/week').json()['dishes']) == 2
    assert client.get('/house/api/week').json()['standings'][0]['points'] == 3
    assert store.conn.execute("SELECT count(*) FROM events WHERE event='house_visit_verdict'").fetchone()[0] == 1


def test_cant_tell_is_private_hide_without_label_or_audit_verdict(house_client):
    client, store = house_client, house_client.app.state.store
    item = late(client)
    sample = store.add_dish_sample([1.] + [0.] * 511, .9)
    store.link_dish_sample(sample, item['id'])
    path = f"/house/api/visits/dish-{item['id']}/verdict"
    assert client.get('/house/api/week').json()['unreviewed_count'] == 1
    assert client.post(path, json={'verdict': 'cant_tell'}).json()['hidden']
    assert client.get('/house/api/week').json()['visits'] == []
    as_person(client, 1)
    board = client.get('/house/api/week').json()
    assert len(board['visits']) == 1 and board['unreviewed_count'] == 1 and board['verdicts'] == []
    assert store.conn.execute('SELECT count(*) FROM house_verdicts').fetchone()[0] == 0
    assert store.conn.execute("SELECT count(*) FROM events WHERE event='house_visit_verdict'").fetchone()[0] == 0

    assert store.remembered_objects() == [] and store.labeled_dish_samples() == []


def test_duplicate_requires_another_original_and_allows_detector_kind_corrections(house_client):
    client, store = house_client, house_client.app.state.store
    canonical, duplicate, wrong = late(client), late(client), late(client, kind='cup')
    path = f"/house/api/visits/dish-{duplicate['id']}/verdict"
    assert client.post(path, json={'verdict': 'duplicate'}).status_code == 400
    assert client.post(path, json={'verdict': 'duplicate', 'of_visit_id': f"dish-{duplicate['id']}"}).status_code == 400
    assert client.post(path, json={'verdict': 'duplicate', 'of_visit_id': 'dish-999999'}).status_code == 404
    result = client.post(path, json={'verdict': 'duplicate', 'of_visit_id': f"dish-{canonical['id']}"})
    assert result.status_code == 200, result.text
    assert store.conn.execute('SELECT of_id FROM house_verdicts WHERE obligation_id=?', (duplicate['id'],)).fetchone()[0] == canonical['id']
    ids = {d['id'] for d in client.get('/house/api/week').json()['dishes']}
    assert duplicate['id'] not in ids and canonical['id'] in ids
    assert client.post(f"/house/api/visits/dish-{wrong['id']}/verdict", json={'verdict': 'duplicate', 'of_visit_id': f"dish-{canonical['id']}"}).status_code == 200


def test_camera_automatic_name_is_reviewable_and_only_human_confirmation_scores(house_client):
    client, store = house_client, house_client.app.state.store
    item = late(client, owner=client.people[0]['id'], quantity=3)
    with store.lock, store.conn:
        store.conn.execute("UPDATE obligations SET attribution='camera',source='vision',suggested_resident_id=? WHERE id=?", (client.people[0]['id'], item['id']))
    board = client.get('/house/api/week').json()
    assert sum(r['points'] for r in board['standings']) == 0
    assert board['dishes'][0]['resident'] is None and board['dishes'][0]['can_name']
    result = client.post(f"/house/api/visits/dish-{item['id']}/name", json={'resident_id': client.people[0]['id']})
    assert result.status_code == 200, result.text
    assert client.get('/house/api/week').json()['standings'][0]['points'] == 6


def test_closed_week_refuses_verdict_and_operator_undo(house_client):
    client, store = house_client, house_client.app.state.store
    league.close_weeks(store, now=utcnow() - timedelta(weeks=2))
    item = late(client)
    path = f"/house/api/visits/dish-{item['id']}/verdict"
    assert client.post(path, json={'verdict': 'clean'}).status_code == 200
    with store.lock, store.conn:
        store.conn.execute('UPDATE obligations SET due_at=? WHERE id=?', (stamp(utcnow() - timedelta(weeks=2)), item['id']))
    assert client.post(path, json={'verdict': 'cant_tell'}).status_code == 409
    operator(client)
    assert client.post(f"/api/league/visits/dish-{item['id']}/undo-verdict", json={}).status_code == 409


def test_sign_up_does_not_block_camera_store_work(house_client, monkeypatch):
    client, store = house_client, house_client.app.state.store
    operator(client)
    person = store.add_resident('Network wait')
    token = client.post(f"/api/league/residents/{person['id']}/join-link", json={}).json()['url'].split('#')[1]
    completed = threading.Event()
    def account(*args):
        def camera_store_work():
            store.residents()
            completed.set()
        worker = threading.Thread(target=camera_store_work, daemon=True)
        worker.start()
        assert completed.wait(1), 'Sign-up held the shared camera/history store lock during network IO.'
        return 'network-wait-account'
    monkeypatch.setattr(client.app.state.house.admin, 'account', account)
    assert client.post('/house/api/join', json={'token': token, 'password': 'test-password'}).status_code == 200


def stored_visit(client, items, *, aliases=None, arrival_seen=False, evidence=True, visit_id='arrival-trip'):
    store = client.app.state.store
    capture = {'visit_id': visit_id, 'obligation_ids': [d['id'] for d in items],
               'canonical_obligation_ids': [d['id'] for d in items if d['id'] not in (aliases or {})],
               'duplicate_of': {str(k): v for k, v in (aliases or {}).items()},
               'window': {'arrival_recorded': arrival_seen}, 'frames': []}
    eid = visit(client, items, visit_id) if evidence else None
    with store.conn:
        if eid:
            store.conn.execute('UPDATE evidence SET capture=? WHERE id=?', (json.dumps(capture), eid))
        store.conn.execute('INSERT INTO arrival_visits VALUES(?,?,?,?)', (visit_id, eid, stamp(), json.dumps(capture)))
        store.conn.executemany('INSERT OR REPLACE INTO arrival_visit_members VALUES(?,?)', [(d['id'], visit_id) for d in items])
    return eid


def test_arrival_aliases_count_once_and_inherit_visit_review(house_client):
    client = house_client
    items = [late(client) for _ in range(4)]
    canonical = items[0]['id']
    aliases = {d['id']: canonical for d in items[1:]}
    stored_visit(client, items, aliases=aliases)
    board = client.get('/house/api/week').json()
    assert len(board['dishes']) == 1 and board['unnamed_count'] == board['unreviewed_count'] == 1
    visit_row = board['visits'][0]
    assert visit_row['dish_ids'] == [canonical] and visit_row['alias_ids'] == list(aliases)
    assert visit_row['title'] == 'Pan' and visit_row['points'] == 2
    # Legacy dish routes for aliases must reach the canonical naming unit too.
    result = client.post(f"/house/api/dishes/{items[-1]['id']}/name", json={'resident_id': client.people[1]['id']})
    assert result.status_code == 200, result.text
    assert result.json()['points'] == 0 and result.json()['resident']['name'] == 'Bo'
    board = client.get('/house/api/week').json()
    assert board['standings'][0]['points'] == 2 and board['standings'][0]['dishes'] == 1
    assert board['unreviewed_count'] == 0
    assert all(a['points'] == 0 and a['resident']['name'] == 'Bo' for a in board['visits'][0]['aliases'])
    operator(client)
    assert client.get('/api/league/week').json()['standings'] == board['standings']
    response = client.post('/api/league/visits/arrival-trip/verdict', json={'verdict': 'clean'})
    assert response.status_code == 200, response.text
    assert all(a['verdict']['kind'] == 'clean' for a in response.json()['aliases'])
    assert client.get('/api/league/week').json()['visits'] == []


def test_untimed_named_observation_scores_but_pickup_without_late_photo_does_not(house_client):
    client, store = house_client, house_client.app.state.store
    league.close_weeks(store, now=utcnow() - timedelta(weeks=2))
    observed, pickup = late(client, verified=False), late(client, verified=False)
    with store.conn:
        store.conn.execute('UPDATE obligations SET timing_known=0 WHERE id IN (?,?)', (observed['id'], pickup['id']))
        store.conn.execute("UPDATE obligations SET lifecycle='resolved',resolved_at=? WHERE id=?", (stamp(), pickup['id']))
    store.add_evidence(observed['id'], 'late-observed', 'late.jpg', 'snapshot',
                       'Matching dish still visible after the deadline', at=utcnow())
    board = client.get('/house/api/week').json()
    assert [d['id'] for d in board['dishes']] == [observed['id']]
    assert board['visits'][0]['arrival_seen'] is False
    result = client.post(f"/house/api/visits/dish-{observed['id']}/name", json={'resident_id': client.people[0]['id']})
    assert result.status_code == 200, result.text
    assert client.get('/house/api/week').json()['standings'][0]['points'] == 2
    # Unknown original arrival must still obey the frozen deadline week.
    with store.conn:
        store.conn.execute('UPDATE obligations SET due_at=? WHERE id=?', (stamp(utcnow() - timedelta(weeks=2)), observed['id']))
    assert client.post(f"/house/api/visits/dish-{observed['id']}/name", json={'resident_id': client.people[1]['id']}).status_code == 409


def test_table_visit_without_filmstrip_and_expired_media_keeps_membership(house_client):
    client = house_client
    items = [late(client), late(client, kind='bowl')]
    stored_visit(client, items, evidence=False)
    board = client.get('/house/api/week').json()
    assert len(board['visits']) == 1 and board['visits'][0]['id'] == 'arrival-trip'
    assert board['visits'][0]['filmstrip_url'] is None
    assert client.post('/house/api/visits/arrival-trip/name', json={'resident_id': client.people[0]['id']}).status_code == 200
    assert client.get('/house/api/week').json()['standings'][0]['points'] == 3


def test_regenerated_visit_supersedes_old_write_routes_and_old_media(house_client):
    client, store = house_client, house_client.app.state.store
    items = [late(client), late(client, kind='bowl')]
    old = visit(client, items, 'old-trip')
    new = stored_visit(client, items, arrival_seen=True)
    with store.conn:
        store.conn.execute('UPDATE evidence SET created_at=? WHERE id=?', (stamp(utcnow() - timedelta(minutes=1)), old))
        store.conn.execute('UPDATE evidence SET expired=1 WHERE id=?', (new,))
    board = client.get('/house/api/week').json()
    assert [v['id'] for v in board['visits']] == ['arrival-trip']
    assert board['visits'][0]['arrival_seen'] is True
    assert board['visits'][0]['filmstrip_url'] is None
    assert client.post('/house/api/visits/old-trip/name', json={'resident_id': client.people[0]['id']}).status_code == 409
    assert client.get('/house/api/week').json()['unreviewed_count'] == 1


def test_human_duplicate_inside_a_visit_does_not_block_naming(house_client):
    client, store = house_client, house_client.app.state.store
    original, alias = late(client), late(client)
    stored_visit(client, [original, alias])
    with store.conn:
        store.mark_duplicate(alias['id'], original['id'], f"resident:{client.people[0]['id']}")
    board = client.get('/house/api/week').json()
    assert len(board['visits']) == 1 and board['visits'][0]['can_name']
    assert board['visits'][0]['dish_ids'] == [original['id']]
    assert board['visits'][0]['points'] == 2
    assert client.post('/house/api/visits/arrival-trip/name', json={'resident_id': client.people[0]['id']}).status_code == 200
    assert client.get('/house/api/week').json()['standings'][0]['points'] == 2


def test_closed_week_keeps_canonical_membership_but_expires_shared_media(house_client):
    client, store = house_client, house_client.app.state.store
    league.close_weeks(store, now=utcnow() - timedelta(weeks=2))
    items = [late(client) for _ in range(2)]
    eid = stored_visit(client, items, aliases={items[1]['id']: items[0]['id']})
    store.action(items[0]['id'], 'confirm', resident_id=client.people[0]['id'])
    for item in items:
        store.set_suggestion(item['id'], client.people[1]['id'], .9)
    old = utcnow() - timedelta(weeks=2)
    with store.conn:
        store.conn.execute('UPDATE obligations SET due_at=?,created_at=?,last_seen_at=?',
                           (stamp(old), stamp(old - timedelta(hours=7)), stamp(old)))
    start = league.week_bounds(now=old)['start']
    board = client.get('/house/api/week', params={'start': start}).json()
    assert board['week']['closed'] and len(board['dishes']) == 1
    assert board['visits'][0]['alias_ids'] == [items[1]['id']]
    assert board['visits'][0]['filmstrip_url']
    assert board['standings'][0]['points'] == 2
    assert board['visits'][0]['guess'] is None
    with store.conn:
        store.conn.execute('UPDATE evidence SET expired=1 WHERE id=?', (eid,))
        store.conn.execute('DELETE FROM arrival_visit_members')
    store.set_suggestion(items[1]['id'], client.people[2]['id'], .9)
    frozen = client.get('/house/api/week', params={'start': start}).json()
    assert frozen['visits'][0]['alias_ids'] == [items[1]['id']]
    assert frozen['visits'][0]['filmstrip_url'] is None
    assert frozen['standings'] == board['standings']
    assert frozen['visits'][0]['guess'] == board['visits'][0]['guess']


def test_alias_deadline_cannot_move_a_physical_dish_into_another_week(house_client):
    client, store = house_client, house_client.app.state.store
    league.close_weeks(store, now=utcnow() - timedelta(weeks=2))
    original, alias = late(client), late(client)
    stored_visit(client, [original, alias], aliases={alias['id']: original['id']})
    old = utcnow() - timedelta(weeks=2)
    with store.conn:
        store.conn.execute('UPDATE obligations SET due_at=?,created_at=? WHERE id=?',
                           (stamp(old), stamp(old - timedelta(hours=3)), original['id']))
    assert client.get('/house/api/week').json()['visits'] == []
    board = client.get('/house/api/week', params={'start': league.week_bounds(now=old)['start']}).json()
    assert len(board['dishes']) == len(board['visits']) == 1
    assert board['visits'][0]['alias_ids'] == [alias['id']]


def test_duplicate_chains_cannot_create_cycles(house_client):
    client, store = house_client, house_client.app.state.store
    first, second, third = [late(client) for _ in range(3)]
    with store.conn:
        store.mark_duplicate(second['id'], first['id'], 'operator')
        store.mark_duplicate(third['id'], second['id'], 'operator')
        with pytest.raises(ValueError, match='itself'):
            store.mark_duplicate(first['id'], third['id'], 'operator')
    board = client.get('/house/api/week').json()
    assert len(board['dishes']) == 1 and board['visits'][0]['alias_ids'] == [second['id'], third['id']]
    assert client.post(f"/house/api/dishes/{third['id']}/name", json={'resident_id': client.people[0]['id']}).status_code == 200
    assert client.get('/house/api/week').json()['standings'][0]['points'] == 2


def test_shared_media_uses_table_membership_even_when_anchor_is_an_alias(house_client):
    client, store = house_client, house_client.app.state.store
    original, alias = late(client), late(client)
    eid = stored_visit(client, [original, alias], aliases={alias['id']: original['id']})
    with store.conn:
        store.conn.execute("UPDATE evidence SET obligation_id=?,capture='{}' WHERE id=?", (alias['id'], eid))
    board = client.get('/house/api/week').json()
    url = board['visits'][0]['filmstrip_url']
    assert url and eid in url
    assert client.get(url).status_code == 200
    response = client.post(f"/house/api/dishes/{alias['id']}/name", json={'resident_id': client.people[0]['id']})
    assert response.status_code == 200, response.text
    assert response.json()['points'] == 0 and response.json()['filmstrip_url']


def test_media_sizes_follow_actual_jpegs_and_cache_header_reads(house_client, monkeypatch):
    import builtins
    from io import BytesIO
    from pathlib import Path

    from PIL import Image

    from wash_dishes import house

    client = house_client
    item = late(client)
    store = client.app.state.store
    for evidence_id, kind, size in [('short-strip', 'filmstrip', (1200, 1177)), ('first', 'snapshot', (640, 360)), ('later', 'snapshot', (960, 540))]:
        output = BytesIO()
        Image.new('RGB', size, '#333333').save(output, 'JPEG')
        (store.root / 'media' / f'{evidence_id}.jpg').write_bytes(output.getvalue())
        capture = {'visit_id': 'short', 'obligation_ids': [item['id']], 'window': {'arrival_recorded': False}}
        store.add_evidence(item['id'], evidence_id, f'{evidence_id}.jpg', kind, 'arrival' if kind == 'filmstrip' else 'Matching dish still visible after the deadline' if evidence_id == 'later' else 'Dish left unattended', capture=capture)
    house._jpeg_size.cache_clear()
    opened = []
    original = builtins.open

    def track(path, mode='r', *args, **kwargs):
        if mode == 'rb' and isinstance(path, (str, Path)) and Path(path).parent == store.root / 'media':
            opened.append(path)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', track)
    for _ in range(2):
        result = client.get('/house/api/week').json()
        for record in [result['dishes'][0], result['visits'][0]]:
            assert (record['filmstrip_width'], record['filmstrip_height']) == (1200, 1177)
            assert (record['photo_width'], record['photo_height']) == (960, 540)
            assert '/house/media/later?' in record['photo_url']
        assert result['visits'][0]['arrival_seen'] is False
    assert len(opened) == 2  # Both URLs share a header cache across dish/visit and repeated reads.
    output = BytesIO()
    Image.new('RGB', (640, 480)).save(output, 'JPEG')
    (store.root / 'media' / 'later.jpg').write_bytes(output.getvalue())
    updated = client.get('/house/api/week').json()['visits'][0]
    assert (updated['photo_width'], updated['photo_height']) == (640, 480)
    assert len(opened) == 3
    with store.conn:
        store.conn.execute("UPDATE evidence SET expired=1 WHERE id='short-strip'")
    expired = client.get('/house/api/week').json()['visits'][0]
    assert expired['filmstrip_url'] is None
    assert expired['filmstrip_width'] is None and expired['filmstrip_height'] is None


def test_operator_and_house_share_the_structured_pick_contract(house_client):
    client = house_client
    for owner, quantity in ((0, 6), (1, 2)):
        item = late(client, kind='plate', quantity=quantity)
        response = client.post(f"/house/api/dishes/{item['id']}/name", json={'resident_id': client.people[owner]['id']})
        assert response.status_code == 200
    chosen = client.get('/house/api/week').json()['pick']
    assert chosen == {'resident_id': client.people[0]['id'], 'name': 'Alex', 'state': 'pick',
                      'points': 6, 'lead': 4, 'needed_points': 0, 'needed_lead': 0,
                      'reason': '6 points · 4 ahead'}
    operator(client)
    assert client.get('/api/league/week').json()['pick'] == chosen


@pytest.mark.parametrize('verdict', ['not_dish', 'clean', 'duplicate'])
@pytest.mark.parametrize('state', ['named', 'disputed', 'settled', 'mixed'])
def test_resident_global_verdict_requires_every_member_nameable(house_client, verdict, state):
    client, store = house_client, house_client.app.state.store
    first, second, original = late(client), late(client), late(client)
    visit(client, [first, second])
    if state == 'mixed':
        store.action(second['id'], 'confirm', resident_id=client.people[1]['id'])
    else:
        assert client.post('/house/api/visits/trip-one/name', json={'resident_id': client.people[1]['id']}).status_code == 200
        if state != 'named':
            as_person(client, 1)
            assert client.post('/house/api/visits/trip-one/dispute', json={'note': 'Not mine'}).status_code == 200
        if state == 'settled':
            as_person(client, 2)
            assert client.post('/house/api/visits/trip-one/settle', json={'decision': 'them'}).status_code == 200
    as_person(client, 1)
    league.close_weeks(store)
    before = [dict(r) for r in store.conn.execute('SELECT * FROM obligations')]
    events = store.conn.execute('SELECT count(*) FROM events').fetchone()[0]
    result = client.post('/house/api/visits/trip-one/verdict', json={'verdict': verdict, **({'of_visit_id': f"dish-{original['id']}"} if verdict == 'duplicate' else {})})
    assert result.status_code == 409
    assert result.json()['detail'] == "Already named — use That wasn't me to dispute it."
    assert before == [dict(r) for r in store.conn.execute('SELECT * FROM obligations')]
    assert store.conn.execute('SELECT count(*) FROM events').fetchone()[0] == events
    # Personal hiding still works even on a named/disputed visit.
    assert client.post('/house/api/visits/trip-one/verdict', json={'verdict': 'cant_tell'}).status_code == 200


def test_resident_can_exclude_unnamed_visit_and_history_contract(house_client):
    client = house_client
    first, second = late(client), late(client)
    visit(client, [first, second])
    result = client.post('/house/api/visits/trip-one/verdict', json={'verdict': 'not_dish'})
    assert result.status_code == 200
    assert result.json()['verdict']['kind'] == 'not_dish'
    assert result.json()['verdict']['by']['name'] == 'Alex'
    as_person(client, 1)
    data = client.get('/house/api/week').json()
    assert data['visits'] == [] and data['dishes'] == []
    assert data['verdicts'][0]['kind'] == 'not_dish'
    assert data['verdicts'][0]['by']['name'] == 'Alex'


def test_read_budgets_are_separate_and_global(house_client):
    client, house = house_client, house_client.app.state.house
    house.week_budget.per_identity = 1
    assert client.get('/house/api/week').status_code == 200
    assert client.get('/house/api/week').status_code == 429
    as_person(client, 1)
    assert client.get('/house/api/week').status_code == 200
    # Authenticated writes do not spend the read or join budgets.
    assert client.post('/house/api/visits/missing/name', json={'resident_id': client.people[0]['id']}).status_code == 404
    house.week_budget.total = 2
    as_person(client, 2)
    assert client.get('/house/api/week').status_code == 429
    assert client.get('/house/api/me').status_code == 200


def test_read_concurrency_and_formatting_release_camera_lock(house_client, monkeypatch):
    client, house = house_client, house_client.app.state.house
    late(client)
    entered, release = threading.Event(), threading.Event()
    original = house.image_size
    def slow_header(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(house, 'image_size', slow_header)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(client.get, '/house/api/week')
        assert entered.wait(5)
        try:
            assert house.store.lock.acquire(timeout=.5), 'JPEG I/O held the camera lock'
            house.store.lock.release()
            assert client.get('/house/api/week').status_code == 429
        finally:
            release.set()
        assert pending.result().status_code == 200


def test_overlapping_reads_wait_for_a_slot_and_waiters_are_capped(house_client, monkeypatch):
    client, house = house_client, house_client.app.state.house
    entered, release = threading.Event(), threading.Event()
    original = house.week
    def slow_week(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return original(*args, **kwargs)
    monkeypatch.setattr(house, 'week', slow_week)
    with ThreadPoolExecutor() as pool:
        first = pool.submit(client.get, '/house/api/week')
        assert entered.wait(5)
        overlap = pool.submit(client.get, '/house/api/week')
        time.sleep(.2)
        release.set()
        # The same phone's overlapping refresh is served once the first read ends.
        assert first.result().status_code == 200 and overlap.result().status_code == 200
    house.week_budget.max_waiting = 0
    entered.clear()
    release.clear()
    with ThreadPoolExecutor() as pool:
        first = pool.submit(client.get, '/house/api/week')
        assert entered.wait(5)
        started = time.monotonic()
        try:
            assert client.get('/house/api/week').status_code == 429
            assert time.monotonic() - started < 1, 'a full waiting line rejects immediately'
        finally:
            release.set()
        assert first.result().status_code == 200


@pytest.mark.parametrize('empty', [False, True])
def test_failed_and_empty_jwks_have_attempt_cooldown(house_client, monkeypatch, empty):
    from urllib.error import URLError
    client, verifier = house_client, house_client.app.state.house.verifier
    calls, entered, release = [], threading.Event(), threading.Event()
    def fetch():
        calls.append(1)
        entered.set()
        assert release.wait(5)
        if empty:
            return {'keys': []}
        raise URLError('offline')
    monkeypatch.setattr(verifier, 'fetch_jwks', fetch)
    with ThreadPoolExecutor() as pool:
        first = pool.submit(client.get, '/house/api/me')
        assert entered.wait(5)
        try:
            # A waiter must return before the refresh's network request completes.
            assert pool.submit(client.get, '/house/api/me').result(timeout=1).status_code == 503
        finally:
            release.set()
        assert first.result().status_code == (401 if empty else 503)
    for _ in range(6):
        assert client.get('/house/api/me').status_code == (401 if empty else 503)
    assert len(calls) == 1
    verifier.attempted_at -= 31
    assert client.get('/house/api/me').status_code == (401 if empty else 503)
    assert len(calls) == 2


def test_two_real_uvicorn_listeners_separate_trust_and_limiter_pools(tmp_path, monkeypatch):
    import socket

    import httpx
    import uvicorn
    monkeypatch.setenv('SUPABASE_URL', 'https://auth.example')
    monkeypatch.setenv('SUPABASE_JWT_SECRET', 'h' * 40)
    with socket.socket() as private, socket.socket() as tunnel:
        for sock in (private, tunnel):
            sock.bind(('127.0.0.1', 0))
            sock.listen()
        private_port, tunnel_port = private.getsockname()[1], tunnel.getsockname()[1]
        app = create_app(Config(tmp_path / 'listeners', password='operator', workers=False), house_tunnel_port=tunnel_port)
        person = app.state.store.add_resident('Alex')
        with app.state.store.conn:
            app.state.store.conn.execute('UPDATE residents SET auth_user_id=? WHERE id=?', ('user', person['id']))
        token = jwt.encode({'sub': 'user', 'iss': 'https://auth.example/auth/v1', 'aud': 'authenticated', 'exp': int(time.time()) + 3600}, 'h' * 40, algorithm='HS256')
        server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False, log_level='critical'))
        with ThreadPoolExecutor() as pool:
            running = pool.submit(server.run, sockets=[private, tunnel])
            try:
                deadline = time.monotonic() + 5
                while not server.started and time.monotonic() < deadline:
                    time.sleep(.01)
                assert server.started
                with httpx.Client(base_url=f'http://127.0.0.1:{private_port}', trust_env=False) as tail, httpx.Client(base_url=f'http://127.0.0.1:{tunnel_port}', trust_env=False) as edge:
                    assert tail.get('/api/health').status_code == 200
                    assert edge.get('/api/health').status_code == 404
                    assert edge.post('/api/login', json={'password': 'operator'}).status_code == 404
                    assert tail.get('/api/health', headers={'Cf-Connecting-IP': '192.0.2.1'}).status_code == 403
                    assert edge.get('/house/api/me', headers={'Authorization': 'Bearer ' + token}).status_code == 200
                    body = {'token': 'x' * 43, 'password': 'synthetic-password'}
                    for i in range(5):
                        assert tail.post('/house/api/join', json=body, headers={'Cf-Connecting-IP': f'fake-{i}', 'X-Forwarded-For': f'192.0.2.{i}'}).status_code == 400
                    assert tail.post('/house/api/join', json=body, headers={'Cf-Connecting-IP': '192.0.2.99'}).status_code == 429
                    assert edge.post('/house/api/join', json=body, headers={'Cf-Connecting-IP': 'not-an-IP'}).status_code == 400
                    for i in range(5):
                        assert edge.post('/house/api/join', json=body, headers={'Cf-Connecting-IP': '192.0.2.1'}).status_code == 400
                    assert edge.post('/house/api/join', json=body, headers={'Cf-Connecting-IP': '192.0.2.1'}).status_code == 429
                    assert edge.post('/house/api/join', json=body, headers={'Cf-Connecting-IP': '2001:db8::1'}).status_code == 400
                    # Fill the isolated public capacity; a fresh writer is still admitted.
                    app.state.house.join_limiter.entries = {f'join:{i}': [time.monotonic()] for i in range(2048)}
                    assert edge.post('/house/api/join', json=body, headers={'Cf-Connecting-IP': '192.0.2.2'}).status_code == 429
                    assert tail.post('/house/api/visits/missing/name', json={'resident_id': person['id']}, headers={'Authorization': 'Bearer ' + token}).status_code == 404
                    assert edge.get('/house/api/login-names').status_code == 404
            finally:
                server.should_exit = True
                running.result(timeout=10)


def test_warm_jwks_key_does_not_wait_for_another_refresh(house_client):
    client, verifier = house_client, house_client.app.state.house.verifier
    assert client.get('/house/api/me').status_code == 200
    with verifier.lock:
        assert client.get('/house/api/me').status_code == 200


def test_media_predicate_cache_budget_and_live_expiry(house_client, monkeypatch):
    client, house = house_client, house_client.app.state.house
    item = late(client)
    eid = visit(client, [item])
    url = client.get('/house/api/week').json()['visits'][0]['filmstrip_url']
    assert client.get(url).status_code == 200
    # A replay uses the small predicate cache, not a league/catalog recomputation.
    from wash_dishes import house_visits
    catalog = house_visits.catalog
    monkeypatch.setattr(house_visits, 'catalog', lambda *a, **k: pytest.fail('Unnecessary media catalog read'))
    assert client.get(url).status_code == 200
    house.media_budget.per_identity = 2
    assert client.get(url).status_code == 429
    house.media_budget.rate.entries.clear()
    with house.store.conn:
        house.store.conn.execute('UPDATE evidence SET expires_at=? WHERE id=?', (stamp(utcnow() - timedelta(seconds=1)), eid))
    monkeypatch.setattr(house_visits, 'catalog', catalog)
    assert client.get(url).status_code == 404


def test_visit_correction_undo_rolls_back_all_members_after_later_decision(house_client):
    client, store = house_client, house_client.app.state.store
    items = [late(client), late(client, kind='bowl')]
    visit(client, items)
    assert client.post('/house/api/visits/trip-one/verdict', json={'verdict': 'not_dish'}).status_code == 200
    store.action(items[1]['id'], 'reopen')
    operator(client)
    assert client.post('/api/league/visits/trip-one/undo-verdict', json={}).status_code == 409
    assert store.obligation(items[0]['id'])['lifecycle'] == 'dismissed'
    assert store.conn.execute('SELECT count(*) FROM house_visit_verdicts').fetchone()[0] == 1
    assert store.conn.execute('SELECT count(*) FROM dish_reviews').fetchone()[0] == 1


def test_duplicate_visit_correction_rolls_back_if_later_member_has_no_target(house_client):
    client, store = house_client, house_client.app.state.store
    items = [late(client), late(client, kind='cup')]
    targets = [late(client), late(client, kind='bowl')]
    visit(client, items)
    visit(client, targets, 'target-trip')
    response = client.post('/house/api/visits/trip-one/verdict', json={'verdict': 'duplicate', 'of_visit_id': 'target-trip'})
    assert response.status_code == 400
    assert all(store.obligation(i['id'])['lifecycle'] == 'open' for i in items)
    assert store.conn.execute('SELECT count(*) FROM dish_reviews').fetchone()[0] == 0
    assert store.conn.execute('SELECT count(*) FROM house_verdicts').fetchone()[0] == 0


def test_review_evidence_orders_tiers_then_newest_and_closes_weak_pending(house_client):
    client, store = house_client, house_client.app.state.store
    weak_unnamed = late(client)
    weak = late(client)
    fair_old, fair_new = late(client), late(client)
    strong = late(client)
    for item, vid, arrival, people in [(fair_old, 'fair-old', True, False), (fair_new, 'fair-new', False, True), (strong, 'strong', True, True)]:
        eid = stored_visit(client, [item], visit_id=vid, arrival_seen=arrival)
        with store.conn:
            capture = json.loads(store.conn.execute('SELECT capture FROM evidence WHERE id=?', (eid,)).fetchone()[0])
            capture['frames'] = [{'person_boxes': [[0, 0, 1, 1]] if people else []}]
            store.conn.execute('UPDATE evidence SET capture=? WHERE id=?', (json.dumps(capture), eid))
            store.conn.execute('UPDATE arrival_visits SET metadata=? WHERE id=?', (json.dumps(capture), vid))
    (store.root / 'models').mkdir(exist_ok=True)
    (store.root / 'models' / 'dish-probe-kitchen.json').write_text(json.dumps({
        'weights': [3.] + [0.] * 511, 'bias': 0., 'threshold': .5, 'proof_threshold': .8}))
    sample = store.add_dish_sample([1.] + [0.] * 511, .99)
    store.link_dish_sample(sample, strong['id'])
    # The newest weak record must never precede a fair/strong one.
    with store.conn:
        newest = utcnow() - timedelta(hours=6, minutes=5)
        store.conn.execute('UPDATE obligations SET created_at=? WHERE id=?', (stamp(newest), weak['id']))
        store.conn.execute('UPDATE obligations SET created_at=? WHERE id=?', (stamp(newest - timedelta(minutes=2)), fair_old['id']))
        store.conn.execute('UPDATE obligations SET created_at=? WHERE id=?', (stamp(newest - timedelta(minutes=1)), fair_new['id']))
    board = client.get('/house/api/week').json()
    assert [v['id'] for v in board['visits']] == ['strong', 'fair-new', 'fair-old', f"dish-{weak['id']}", f"dish-{weak_unnamed['id']}"]
    assert [v['evidence'] for v in board['visits']] == ['strong', 'fair', 'fair', 'weak', 'weak']
    assert board['visits'][-1]['reason'] == 'Arrival not recorded'
    assert (board['clear_count'], board['weak_count'], board['unreviewed_count']) == (3, 2, 5)
    assert sum(p['points'] for p in board['standings']) == 0
    # Weak evidence remains nameable by a human who knows, and still scores normally.
    assert client.post(f"/house/api/visits/dish-{weak['id']}/name", json={'resident_id': client.people[0]['id']}).status_code == 200
    named = client.get('/house/api/week').json()
    assert named['weak_count'] == 1 and named['standings'][0]['points'] == 2
    with store.conn:
        old = utcnow() - timedelta(weeks=2)
        store.conn.execute('UPDATE obligations SET due_at=?,created_at=?,last_seen_at=?',
                           (stamp(old), stamp(old - timedelta(hours=7)), stamp(old)))
    prior = league.week_bounds(now=utcnow() - timedelta(weeks=2))['start']
    with store.conn:
        store.conn.execute('DELETE FROM league_weeks WHERE start=?', (prior,))  # replace the empty startup fixture
        # Simulate a league that was already running then; pre-start weeks are never frozen.
        store.conn.execute('UPDATE league_start SET start_week=? WHERE id=1', (prior,))
    frozen = client.get('/house/api/week', params={'start': prior}).json()
    assert frozen['week']['closed'] and frozen['weak_count'] == 0
    assert frozen['clear_count'] == 3 and frozen['unreviewed_count'] == 3
    assert frozen['standings'][0]['points'] == 2
    assert len(frozen['visits']) == 5  # history survives, including weak evidence


def test_confident_saved_still_is_fair_without_arrival_and_expiry_downgrades(house_client):
    client, store = house_client, house_client.app.state.store
    item = late(client)
    store.add_evidence(item['id'], 'later-only', 'later.jpg', 'snapshot', 'Matching dish still visible after the deadline')
    (store.root / 'models').mkdir(exist_ok=True)
    (store.root / 'models' / 'dish-probe-kitchen.json').write_text(json.dumps({
        'weights': [3.] + [0.] * 511, 'bias': 0., 'threshold': .5, 'proof_threshold': .8}))
    sample = store.add_dish_sample([1.] + [0.] * 511, .99)
    store.link_dish_sample(sample, item['id'])
    board = client.get('/house/api/week').json()
    assert board['visits'][0]['evidence'] == 'fair'
    assert board['visits'][0]['arrival_seen'] is False
    assert (board['clear_count'], board['weak_count']) == (1, 0)
    with store.conn:
        store.conn.execute("UPDATE evidence SET expired=1 WHERE id='later-only'")
    expired = client.get('/house/api/week').json()
    assert expired['visits'][0]['evidence'] == 'weak'
    assert (expired['clear_count'], expired['weak_count']) == (0, 1)
    assert sum(p['points'] for p in expired['standings']) == 0


@pytest.mark.parametrize('features,expected', [
    ([-1, -1], 'weak'),  # every canonical member has an object hint
    ([-1, 1], 'fair'),   # a real dish keeps the whole trip visible
    ([-1, None], 'fair'),  # an unscored member cannot be silently hidden
])
def test_object_hints_cannot_hide_a_mixed_visit(house_client, features, expected):
    client, store = house_client, house_client.app.state.store
    items = [late(client), late(client)]
    stored_visit(client, items, visit_id='mixed-objects', arrival_seen=True)
    models = store.root / 'models'
    models.mkdir(exist_ok=True)
    (models / 'dish-review-probe.json').write_text(json.dumps({
        'weights': [10.] + [0.] * 511, 'bias': 0., 'threshold': .35, 'retain_threshold': .65}))
    for item, feature in zip(items, features):
        if feature is not None:
            sample = store.add_dish_sample([0., 1.] + [0.] * 510, .9,
                                          tight_embedding=[float(feature)] + [0.] * 511)
            store.link_dish_sample(sample, item['id'])
    board = client.get('/house/api/week').json()
    visit = next(v for v in board['visits'] if v['id'] == 'mixed-objects')
    assert visit['evidence'] == expected
    assert set(visit['dish_ids']) == {i['id'] for i in items}
    assert visit['can_name'] is True
    assert sum(p['points'] for p in board['standings']) == 0


@pytest.mark.parametrize('verdict,expected', [('not_dish', 'weak'), ('clean', 'fair')])
def test_household_object_answer_teaches_review_and_undo_restores_it(house_client, verdict, expected):
    client, store = house_client, house_client.app.state.store
    store.set_settings({'areas': [{'id': 'table', 'name': 'Table', 'role': 'dirty', 'box': [0, 0, 1, 1]}]})
    original, recurring = late(client), late(client)
    stored_visit(client, [recurring], visit_id='recurring-object', arrival_seen=True)
    for item in [original, recurring]:
        with store.conn:
            store.conn.execute('UPDATE obligations SET box=?,location=? WHERE id=?',
                               (json.dumps([.2, .2, .1, .1]), 'Table', item['id']))
        store.link_dish_sample(store.add_dish_sample([1.] + [0.] * 511, .9), item['id'])
    getattr(store, 'mark_' + verdict)([original['id']], 'operator')
    def tier():
        visits = client.get('/house/api/week').json()['visits']
        return next(v['evidence'] for v in visits if v['id'] == 'recurring-object')
    assert tier() == expected
    store.undo_dish_correction(original['id'], 'operator')
    assert tier() == 'fair'


def test_snapshot_thumbnail_preserves_original_and_rechecks_visibility(house_client):
    from io import BytesIO

    from PIL import Image

    client, store = house_client, house_client.app.state.store
    item = late(client)
    output = BytesIO()
    Image.new('RGB', (2304, 1296), '#448866').save(output, 'JPEG')
    original = output.getvalue()
    eid = client.app.state.media.save_snapshot(item['id'], original, 'Dish left unattended')
    url = client.get('/house/api/week').json()['dishes'][0]['photo_url']
    path = urlsplit(url).path + '?' + urlsplit(url).query
    client.headers.pop('Authorization')
    small = client.get(path + '&w=640')
    assert small.status_code == 200
    assert small.headers['cache-control'] == 'private, no-store'
    assert Image.open(BytesIO(small.content)).size == (640, 360)
    assert len(small.content) < len(original)
    assert client.get(path).content == original
    assert client.get(path + '&w=640').content == small.content
    assert not (store.root / 'house-thumbnails').exists()
    assert client.get(path + '&w=160').content == small.content
    assert client.get(path.replace('sig=', 'sig=invalid') + '&w=640').status_code == 403
    # A warm derived file must not outlive the source's authorization or expiry.
    with store.lock, store.conn:
        store.conn.execute('UPDATE evidence SET expired=1 WHERE id=?', (eid,))
    assert client.get(path + '&w=640').status_code == 404


def test_thumbnail_cache_tracks_replaced_sources_and_is_bounded(tmp_path, monkeypatch):
    from io import BytesIO

    from PIL import Image

    from wash_dishes import house_images

    monkeypatch.setattr(house_images, 'MAX_FILES', 2)
    cache = house_images.Thumbnails()
    source = tmp_path / 'source.jpg'
    outputs = []
    for size in [(1280, 720), (1600, 1200), (1920, 960)]:
        Image.new('RGB', size, '#884466').save(source, 'JPEG')
        outputs.append(cache.image(source))
    assert [Image.open(BytesIO(data)).size for data in outputs] == [(640, 360), (640, 480), (640, 320)]
    assert len(cache.cache) == 2
    assert sum(map(len, cache.cache.values())) <= house_images.MAX_BYTES
    assert Image.open(source).size == (1920, 960)


def test_house_admission_bounds_auth_work_before_it_enters_sync_workers(house_client, monkeypatch):
    client, house = house_client, house_client.app.state.house
    entered, release = threading.Event(), threading.Event()
    lock = threading.Lock()
    running = 0
    peak = 0
    original = house.verifier.subject

    def blocked(token):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
            if running == 2:
                entered.set()
        try:
            assert release.wait(5)
            return original(token)
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(house.verifier, 'subject', blocked)
    with ThreadPoolExecutor(max_workers=10) as pool:
        requests = [pool.submit(client.get, '/house/api/me') for _ in range(10)]
        try:
            assert entered.wait(3)
            time.sleep(.1)
            with lock:
                assert peak == 2
        finally:
            release.set()
        assert [r.result().status_code for r in requests] == [200] * 10
    assert peak == 2


def test_week_gzip_negotiation_preserves_json_and_private_policy(house_client):
    import gzip

    client = house_client
    for _ in range(5):
        late(client)
    plain = client.get('/house/api/week', headers={'Accept-Encoding': 'identity'})
    with client.stream('GET', '/house/api/week', headers={'Accept-Encoding': 'gzip'}) as zipped:
        compressed = b''.join(zipped.iter_raw())
    assert plain.status_code == zipped.status_code == 200
    assert 'content-encoding' not in plain.headers
    assert zipped.headers['content-encoding'] == 'gzip'
    assert zipped.headers['cache-control'] == 'private, no-store'
    assert 'accept-encoding' in zipped.headers['vary'].lower()
    # No photos in this fixture, so signatures cannot tick between the reads.
    assert plain.json() == json.loads(gzip.decompress(compressed))
    assert len(compressed) < len(plain.content)


def test_fixed_spot_story_leads_single_dish_visit_without_changing_names_or_membership(house_client):
    client, store = house_client, house_client.app.state.store
    item = late(client)
    old_id = stored_visit(client, [item], visit_id='story-visit')
    before = dict(store.conn.execute('SELECT * FROM obligations WHERE id=?',(item['id'],)).fetchone())
    members = [tuple(r) for r in store.conn.execute('SELECT * FROM arrival_visit_members')]
    store.add_evidence(item['id'], 'test-story', 'test-story.jpg', 'filmstrip', 'dish story',
                       capture={'frames':[{'person_boxes':[[.3,.2,.2,.7]]}]})
    data = client.get('/house/api/week').json()
    assert '/house/media/test-story?' in data['visits'][0]['filmstrip_url']
    assert '/house/media/test-story?' in data['dishes'][0]['filmstrip_url']
    assert data['visits'][0]['id'] == 'story-visit'
    assert data['visits'][0]['reason'] is None  # No stale 'No one in the photos'.
    assert data['visits'][0]['arrival_seen'] is False
    assert dict(store.conn.execute('SELECT * FROM obligations WHERE id=?',(item['id'],)).fetchone()) == before
    assert [tuple(r) for r in store.conn.execute('SELECT * FROM arrival_visit_members')] == members
    with store.conn:
        store.conn.execute("UPDATE evidence SET expired=1 WHERE id='test-story'")
    fallback = client.get('/house/api/week').json()
    assert old_id in fallback['visits'][0]['filmstrip_url']


def test_backfilled_story_can_display_on_closed_week_without_rewriting_frozen_scores(house_client):
    client, store = house_client, house_client.app.state.store
    old = utcnow()-timedelta(weeks=2)
    league.close_weeks(store,now=old)
    item = late(client)
    stored_visit(client,[item],visit_id='frozen-story-visit')
    store.action(item['id'],'confirm',resident_id=client.people[0]['id'])
    with store.conn:
        store.conn.execute('UPDATE obligations SET due_at=?,created_at=? WHERE id=?',
                           (stamp(old),stamp(old-timedelta(hours=3)),item['id']))
    start = league.week_bounds(now=old)['start']
    before = client.get('/house/api/week',params={'start':start}).json()
    frozen = store.conn.execute('SELECT snapshot FROM league_weeks WHERE start=?',(start,)).fetchone()[0]
    store.add_evidence(item['id'],'backfilled-story','backfilled-story.jpg','filmstrip','dish story')
    after = client.get('/house/api/week',params={'start':start}).json()
    assert '/house/media/backfilled-story?' in after['visits'][0]['filmstrip_url']
    assert after['standings']==before['standings'] and not after['visits'][0]['can_name']
    assert store.conn.execute('SELECT snapshot FROM league_weeks WHERE start=?',(start,)).fetchone()[0]==frozen


@pytest.mark.parametrize('agrees', [True, False])
def test_reviewed_use_suggestion_counts_only_after_a_normal_human_name(house_client, monkeypatch, agrees):
    from scripts.house_e2e.seed import use_proof
    from wash_dishes import house_presence, house_suggestions

    client, store = house_client, house_client.app.state.store
    item = late(client)
    oid = item['id']
    when = parse_stamp(item['created_at'])
    with store.conn:
        store.conn.execute('UPDATE obligations SET due_at=? WHERE id=?', (stamp(when + timedelta(minutes=1)), oid))
    use_proof(store, oid, when, [1, 0, 0], pictures=True)
    known = store.create_obligation(None, [{'kind': 'cup', 'quantity': 1}], candidate=True, at=when-timedelta(days=1))
    store.add_person_sample(known['id'], [1, 0, 0], at=when-timedelta(days=1), cue='head')
    store.action(known['id'], 'confirm', resident_id=client.people[1]['id'], now=when-timedelta(hours=20))
    path = f'/house/api/visits/dish-{oid}'
    assert client.get(path + '/guess').json() == {'guess': None}

    # The production scorer and proof media still run against the normal API.
    (store.root / house_suggestions.REPORT).write_text(json.dumps({
        'policy': house_suggestions.POLICY, 'active': True, 'threshold': 2, 'at': stamp(),
        'held_out': {'precision': .9},
    }))
    monkeypatch.setattr(house_presence, 'moments', lambda *_: {'moments': [
        {'start': when.timestamp() - 20, 'end': when.timestamp() - 5},
    ]})
    guess = client.get(path + '/guess').json()['guess']
    assert guess['resident_id'] == client.people[1]['id']
    assert guess['score'] >= 2 and guess['confidence'] == .9
    assert guess['evidence'][0]['earlier_activity_at'] == when.timestamp() - 10
    image = urlsplit(guess['evidence'][0]['image_url'])
    assert client.get(f'{image.path}?{image.query}').status_code == 200
    assert client.get(path + '/guess').json()['guess']['suggestion_id'] == guess['suggestion_id']
    assert store.obligation(oid)['resident_id'] is None
    assert not any(r['points'] for r in client.get('/house/api/week').json()['standings'])
    assert client.get('/api/league/naming-suggestions').status_code == 401
    operator(client)
    assert client.get('/api/league/naming-suggestions').json()['last_14_days']['agreement'] is None

    selected = client.people[1 if agrees else 2]['id']
    response = client.post(path + '/name', json={'resident_id': selected, 'basis': 'evidence',
                                                 'suggestion_id': guess['suggestion_id']})
    assert response.status_code == 200, response.text
    assert response.json()['resident']['id'] == selected
    assert response.json()['named_by']['id'] == client.people[0]['id']
    assert client.get(path + '/guess').json() == {'guess': None}
    assert client.get('/api/league/naming-suggestions').json()['last_14_days'] == {
        'offered_cases': 1, 'answered_cases': 1, 'confirmed': int(agrees),
        'changed': int(not agrees), 'agreement': float(agrees),
    }

    as_person(client, 1 if agrees else 2)
    assert client.post(path + '/dispute', json={'note': 'Wrong person'}).is_success
    as_person(client, 2 if agrees else 1)
    assert client.post(path + '/settle', json={'decision': 'not_them'}).is_success
    as_person(client, 0)
    renewed = client.get(path + '/guess').json()['guess']
    assert renewed['suggestion_id'] != guess['suggestion_id']


def test_replay_cannot_use_a_name_confirmed_after_the_visit(house_client):
    from scripts.house_e2e.seed import use_proof
    from wash_dishes import house_suggestions

    store = house_client.app.state.store
    at = utcnow() - timedelta(days=2)
    store.set_settings({'deadline_minutes': 1})
    sample = store.create_obligation(None, [{'kind': 'cup', 'quantity': 1}], candidate=True, at=at-timedelta(days=1))
    store.add_person_sample(sample['id'], [1, 0, 0], at=at-timedelta(days=1), cue='head')
    store.action(sample['id'], 'confirm', resident_id=house_client.people[1]['id'], now=at+timedelta(hours=2))
    dish = store.create_obligation(None, [{'kind': 'cup', 'quantity': 1}], source='camera', candidate=True, at=at)
    use_proof(store, dish['id'], at, [1, 0, 0])
    store.action(dish['id'], 'confirm', resident_id=house_client.people[1]['id'], now=at+timedelta(hours=1))
    ids = [dish['id']]
    proofs = house_suggestions.proof_rows(store, ids)
    assert house_suggestions.candidate(store, ids, proofs)
    evaluation = house_suggestions.evaluate(store)
    assert evaluation['held_out']['cases'] == 1
    assert evaluation['candidate_cases'] == 0
    assert not evaluation['active']


def test_empty_week_distinguishes_camera_pause_from_healthy_coverage(house_client, monkeypatch):
    import os

    from wash_dishes import coverage, learning_state

    client, store = house_client, house_client.app.state.store
    now = utcnow()
    monkeypatch.setattr(coverage, 'utcnow', lambda: now)
    monkeypatch.setattr(learning_state, 'utcnow', lambda: now)
    store.set_settings({'camera_enabled': True, 'vision_enabled': True})

    def status():
        response = client.get('/house/api/week')
        assert response.status_code == 200
        week = response.json()
        assert week['clear_count'] == 0
        return week['coverage']

    assert status()['state'] == 'unknown'
    learning_state.note(store.root, stamp(now), 0, loaded=True, zones_settled=False)
    assert status()['state'] == 'paused'
    assert status()['since'] == stamp(now)
    learning_state.note(store.root, stamp(now), 0, loaded=True, zones_settled=True)
    assert status()['state'] == 'unknown'  # No completed recording yet.
    marker = store.root / 'last-closed-segment'
    marker.touch()
    os.utime(marker, (now.timestamp(), now.timestamp()))
    assert status()['state'] == 'ready'
    assert client.get('/api/ready').status_code == 200
    now += timedelta(minutes=1)
    assert status()['state'] == 'unknown'
    assert client.get('/api/ready').status_code == 503
    assert client.get('/api/health').json()['coverage'] == 'unknown'
