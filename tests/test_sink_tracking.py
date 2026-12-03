from datetime import timedelta

import pytest
from test_house_api import house_client  # noqa: F401
from test_inventory import AREAS, Kitchen, cv2

from wash_dishes import house_cleanup, league
from wash_dishes.media import Media
from wash_dishes.store import Store, parse_stamp, stamp, utcnow


class TransferKitchen(Kitchen):
    """Drive the inventory with the live detector's full-view and area inputs."""

    def frame(self, person=None, *, seconds=1, areas=AREAS, generation="camera-1"):
        self.at += timedelta(seconds=seconds)
        image = self.image()
        jpeg = cv2.imencode('.jpg', image)[1].tobytes()
        detections = self.detect({"box": [0, 0, 1, 1]})
        if person:
            detections.append({"kind": "person", "score": .9, "track_id": 13, "box": person})
        self.inventory.process({"detections": detections}, image, jpeg, areas, generation, self.at, self.detect)


@pytest.fixture
def kitchen(store, media):
    kitchen = TransferKitchen(store, media)
    kitchen.at = utcnow() - timedelta(days=9)
    kitchen.wait(5)
    return kitchen


def deposit(kitchen, *, baseline=False):
    if baseline:
        kitchen.put('plate', 'plate', 'counter', dx=.20)()
        kitchen.inventory.reset()
    else:
        kitchen.visit('counter', change=kitchen.put('plate', 'plate', 'counter', dx=.20))
    kitchen.wait(40)
    [item] = kitchen.items()
    return item


def move_into_sink(kitchen, *, hide=True, competing=False, no_dish_track=False):
    person = [.13, .24, .38, .60]
    for x in [.20, .23, .26, .29, .32]:
        kitchen.dishes['plate'] = ('plate', [x, .58, .06, .08])
        if competing and x == .26:
            kitchen.dishes['other'] = ('plate', [.25, .61, .06, .08])
        if no_dish_track and x > .20:
            kitchen.hidden.add('plate')
        kitchen.frame(person)
    into_sink_at = kitchen.at
    if hide:
        kitchen.take('plate')()
    kitchen.dishes.pop('other', None)
    kitchen.wait(6)
    return into_sink_at


def test_occluded_sink_transfer_keeps_one_case_at_its_original_deadline(kitchen):
    first = deposit(kitchen)
    into_sink_at = move_into_sink(kitchen)
    after = parse_stamp(first['followup_at']) + timedelta(days=8)
    kitchen.store.scan_deadlines(now=after)
    league.start_week(kitchen.store, now=parse_stamp(first['created_at']))
    league.close_weeks(kitchen.store, now=after)

    [item] = kitchen.items()
    assert item['id'] == first['id']
    assert item['lifecycle'] == 'open'
    assert item['followup_at'] == first['followup_at'] and item['resident_id'] is None
    assert item['location'] == first['location'] and item['box'] == first['box']
    assert all(any(e['id'] == original['id'] for e in item['evidence']) for original in first['evidence'])
    assert item['left_out_at'] is None and not item['overdue_verified'] and not item['resolved_at']
    assert not any(e['capture'].get('stage') == 'later' for e in item['evidence'])
    [cleanup] = house_cleanup.items(kitchen.store, after)
    assert (cleanup['id'], cleanup['location'], cleanup['visibility']) == (first['id'], 'Sink', 'last_seen')
    assert cleanup['last_seen_at'] == stamp(into_sink_at)
    assert kitchen.store.evidence(cleanup['evidence_id'])['created_at'] == stamp(into_sink_at)
    assert league.result(kitchen.store, league.week_bounds(now=parse_stamp(first['followup_at']))['start'],
                         now=after)['dishes'] == []


@pytest.mark.parametrize('competing,no_dish_track', [(True, False), (False, True)])
def test_lookalike_or_person_proximity_does_not_claim_a_sink_move(kitchen, competing, no_dish_track):
    original = deposit(kitchen)
    move_into_sink(kitchen, competing=competing, no_dish_track=no_dish_track)
    item = kitchen.store.obligation(original['id'])
    assert not any(e['event'] == 'dish_moved' for e in item['events'])
    [card] = house_cleanup.items(kitchen.store, kitchen.at)
    assert card['id'] == original['id'] and card['location'] == 'Counter'
    assert card['cleanup_status'] == 'out' and card['visibility'] == 'last_seen'


def test_unnamed_baseline_survives_store_restart_zone_rename_and_carry_timeout(kitchen, monkeypatch):
    first = deposit(kitchen, baseline=True)
    into_sink_at = move_into_sink(kitchen)
    later = into_sink_at + timedelta(days=2)
    kitchen.store.scan_deadlines(now=later)
    assert not kitchen.store.close_unclaimed(first['id'], at=later)
    assert not kitchen.store.repair_left_out(now=later)['changes']

    restarted_store = Store(kitchen.store.root)
    try:
        restarted = TransferKitchen(restarted_store, Media(restarted_store.root, restarted_store))
        restarted.at = later
        renamed = [a | {"name": "Main basin"} if a["id"] == "sink" else a for a in AREAS]
        restarted.frame(areas=renamed, generation="camera-restart")
        restarted.frame(areas=renamed, seconds=660, generation="camera-restart")
        [case] = house_cleanup.items(restarted_store, restarted.at)
        assert (case['visibility'], case['location'], case['due_at']) == ('last_seen', 'Main basin', None)
        assert case['last_seen_at'] == stamp(into_sink_at)

        league.start_week(restarted_store, now=parse_stamp(first['created_at']))
        # A resident can still report after the separate scoring week closes.
        monkeypatch.setattr(house_cleanup, 'utcnow', lambda: into_sink_at + timedelta(days=9))
        resident = restarted_store.add_resident('A resident')
        receipt = house_cleanup.report(restarted_store, first['id'], resident['id'])
        assert receipt['cleanup_status'] == 'reported_washed'
        assert house_cleanup.report(restarted_store, first['id'], resident['id']) == receipt
        [same] = restarted_store.obligations(history=True)
        assert same["lifecycle"] == "open" and same["resolved_at"] is None and same["cleaner_id"] is None
        assert same["followup_at"] == first["followup_at"] and same["resident_id"] is None
        assert sum(e["event"] == "dish_moved" for e in restarted_store.obligation(first["id"])["events"]) == 1
    finally:
        restarted_store.close()


def test_visible_sink_dish_keeps_real_deadline_cleanup_photo_and_linked_rack_receipt(kitchen):
    kitchen.store.set_settings({"deadline_minutes": 5})
    first = deposit(kitchen)
    move_into_sink(kitchen, hide=False)
    kitchen.frame(seconds=310)  # settled recheck after the original deadline
    [case] = house_cleanup.items(kitchen.store, kitchen.at)
    assert case['location'] == 'Sink' and 'visibility' not in case
    evidence = kitchen.store.evidence(case['evidence_id'])
    assert evidence['label'].startswith('Matching dish visible in the sink')
    assert evidence['created_at'] == stamp(kitchen.at)
    checkpoint = kitchen.store.obligation(first['id'])
    assert checkpoint['left_out_at'] is None and not checkpoint['overdue_verified']
    assert not any(e['capture'].get('stage') == 'later' for e in checkpoint['evidence'])

    for x in [.32, .35, .38, .41, .44, .47, .50, .53]:
        kitchen.dishes['plate'] = ('plate', [x, .58, .06, .08])
        kitchen.frame([.30, .24, .37, .60])
    kitchen.wait(6)
    [receipt] = house_cleanup.items(kitchen.store, kitchen.at)
    assert (receipt['id'], receipt['location'], receipt['cleanup_status']) == (first['id'], 'Rack', 'verified_removed')
    assert kitchen.store.evidence(receipt['evidence_id'])['label'].startswith('Possible clean destination')
    [same] = kitchen.items()
    assert same['lifecycle'] == 'resolved' and same['closure_kind'] == 'removed'
    assert same['cleaner_id'] is None and not same['overdue_verified'] and same['left_out_at'] is None


def test_upgrade_retains_a_legacy_sink_location_without_creating_a_move_receipt(kitchen):

    original = deposit(kitchen)
    store = kitchen.store
    store.set_settings({"areas": AREAS})
    [track] = store.load_scene()
    track.update(area_id='sink', role='sink', sink_seen=True, box=[.32, .58, .06, .08])
    store.save_scene([track])
    store.event('dish_moved', 'Plate moved from Counter to Sink', original['id'])
    # Reopen the pre-change schema with the same legacy event and persisted scene.
    with store.lock, store.conn:
        store.conn.execute('ALTER TABLE obligations DROP COLUMN location_context')
        store.conn.execute('PRAGMA user_version=8')
    upgraded = Store(store.root)
    try:
        restarted = TransferKitchen(upgraded, Media(upgraded.root, upgraded))
        restarted.at = kitchen.at + timedelta(days=2)
        restarted.frame()
        upgraded.scan_deadlines(now=restarted.at)
        [case] = house_cleanup.items(upgraded, restarted.at)
        assert (case['location'], case['visibility']) == ('Sink', 'last_seen')
        assert 'evidence_id' not in case
        assert upgraded.obligation(original['id'])['lifecycle'] == 'open'
    finally:
        upgraded.close()


def test_interrupted_move_save_reuses_the_actual_receipt(kitchen, monkeypatch):
    first = deposit(kitchen)
    save = kitchen.store.record_tracked_move
    attempts = []

    def fail_once(*args, **kwargs):
        attempts.append(kwargs['evidence_id'])
        if len(attempts) == 1:
            raise OSError('temporary write error')
        return save(*args, **kwargs)

    monkeypatch.setattr(kitchen.store, 'record_tracked_move', fail_once)
    with pytest.raises(OSError, match='temporary write error'):
        move_into_sink(kitchen)
    kitchen.frame()
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    item = kitchen.store.obligation(first['id'])
    assert item['location_context']['evidence_id'] == attempts[0]
    assert sum(e['capture'].get('stage') == 'movement' for e in item['evidence']) == 1
    assert sum(e['event'] == 'dish_moved' for e in item['events']) == 1


def test_human_cleanup_can_end_a_named_case_without_inventing_lateness(kitchen):
    first = deposit(kitchen)
    person = kitchen.store.add_resident('A resident')
    kitchen.store.action(first['id'], 'confirm', resident_id=person['id'], now=kitchen.at)
    move_into_sink(kitchen)
    later = parse_stamp(first['due_at']) + timedelta(minutes=90)
    item = kitchen.store.obligation(first['id'], now=later)
    assert item['lifecycle'] == 'open' and item['status'] != 'overdue'
    resolved = kitchen.store.action(first['id'], 'resolve', cleaner_id=person['id'], now=later)
    assert resolved['lifecycle'] == 'resolved' and resolved['cleaner_id'] == person['id']
    assert not resolved['overdue_verified'] and resolved['left_out_at'] is None


def test_passing_a_rack_without_a_settled_dish_does_not_verify_cleanup(kitchen):
    first = deposit(kitchen)
    move_into_sink(kitchen, hide=False)
    kitchen.frame(seconds=62)
    for x in [.32, .35, .38, .41, .44, .47, .50, .53]:
        kitchen.dishes['plate'] = ('plate', [x, .58, .06, .08])
        kitchen.frame([.30, .24, .37, .60])
    kitchen.take('plate')()
    kitchen.wait(6)
    kitchen.frame(seconds=1900)
    [case] = house_cleanup.items(kitchen.store, kitchen.at)
    assert case['cleanup_status'] == 'out' and case['visibility'] == 'last_seen'
    item = kitchen.store.obligation(first['id'])
    assert item['lifecycle'] == 'open'
    assert not any(e['event'] == 'cleanup_candidate' for e in item['events'])


def test_resident_week_and_report_return_last_seen_without_a_point(house_client):  # noqa: F811
    client = house_client
    state = client.app.state
    kitchen = TransferKitchen(state.store, state.media)
    kitchen.wait(5)
    first = deposit(kitchen)
    last_seen = move_into_sink(kitchen)
    week = client.get('/house/api/week')
    assert week.is_success
    [cleanup] = week.json()['cleanup_items']
    assert cleanup['id'] == first['id'] and cleanup['visibility'] == 'last_seen'
    assert (cleanup['location'], cleanup['last_seen_at'], cleanup['due_at']) == ('Sink', stamp(last_seen), first['due_at'])
    assert cleanup['evidence_id'] and not week.json()['dishes']
    receipt = f"/house/api/dishes/{first['id']}/cleanup-photos/{cleanup['evidence_id']}"
    assert cleanup['evidence_at'] == stamp(last_seen)
    assert client.get(receipt, headers={'Authorization': ''}).status_code == 401
    image = client.get(receipt)
    assert image.status_code == 200 and image.headers['content-type'] == 'image/jpeg'
    assert image.content == state.media.safe_path(state.store.evidence(cleanup['evidence_id'])['filename']).read_bytes()
    assert client.get(receipt.replace(f"/{first['id']}/", "/99999/")).status_code == 404
    report = client.post(f"/house/api/dishes/{first['id']}/washed", json={})
    assert report.is_success
    assert report.json()['cleanup_status'] == 'reported_washed'
    assert report.json()['evidence_id'] == cleanup['evidence_id']
    assert state.store.obligation(first['id'])['lifecycle'] == 'open'
    state.store.expire_evidence(cleanup['evidence_id'])
    assert client.get(receipt).status_code == 404
