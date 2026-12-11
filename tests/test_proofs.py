import json
import sqlite3
from datetime import timedelta

import pytest
from test_sequences import jpeg

from wash_dishes.proofs import Proofs
from wash_dishes.store import parse_stamp, stamp, utcnow

LATE = "Matching dish still visible after the deadline; dirty status requires review"
BOX = [.3, .5, .1, .1]


def late_dish(store, media, *, seen_minutes_ago=5, timing_known=True):
    now = utcnow()
    item = store.create_obligation(None, [{"kind": "cup", "quantity": 1}], candidate=True, source="vision",
                                   at=now - timedelta(hours=3), box=BOX, location="Dining table", timing_known=timing_known)
    media.save_snapshot(item["id"], jpeg((90, 90, 90)), LATE, at=now - timedelta(minutes=20), capture={"stage": "later", "box": BOX})
    seen(store, item["id"], seen_minutes_ago)
    return item


def seen(store, obligation_id, minutes_ago):
    with store.lock, store.conn:
        store.conn.execute("UPDATE obligations SET last_seen_at=? WHERE id=?", (stamp(utcnow() - timedelta(minutes=minutes_ago)), obligation_id))


def found(box, logged, until, **kwargs):
    return {key: {"at": logged - 60 + i * 10, "diff": 1.0, "jpeg": jpeg((40 + i * 60, 40, 40))}
            for i, key in enumerate(("before", "putting", "left"))}


def review_passes(store):
    """What proof_review.review() saves once it has seen someone using every held dish."""
    with store.lock, store.conn:
        store.conn.execute("""UPDATE proofs SET status='ready',data=json_set(data,'$.review',json('{"passed":true}'))
            WHERE status='review'""")


def test_a_late_dish_is_traced_once_and_shown_only_while_it_is_out(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    assert proofs.run_once(found) == item["id"]
    assert proofs.run_once(found) is None
    review_passes(store)
    [shown] = proofs.items()
    assert shown["dish"] == "cup" and shown["resident_name"] is None
    assert proofs.image(item["id"]).startswith(b"\xff\xd8")
    seen(store, item["id"], 45)
    assert proofs.items() == []
    seen(store, item["id"], 1)
    store.action(item["id"], "resolve")
    assert proofs.items() == []


def test_dishes_first_seen_already_out_are_searched_too_and_progress_is_counted(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media, timing_known=False)
    store.create_obligation(None, [{"kind": "bowl", "quantity": 1}], candidate=True, source="vision", box=BOX)
    assert proofs.progress() == {"checking": 1, "upcoming": 1}
    assert proofs.run_once(found) == item["id"]
    review_passes(store)
    assert proofs.progress()["checking"] == 0 and len(proofs.items()) == 1


@pytest.mark.parametrize("outcome,known", [({}, True), ({"moved_arrival": True}, False), ("dish already there in the before picture", False)])
def test_a_dish_first_seen_already_out_gets_the_put_down_time_the_footage_shows(store, media, outcome, known):
    proofs = Proofs(store.root, store, media, check=lambda *_: outcome)
    item = late_dish(store, media, timing_known=False)
    first_seen = parse_stamp(item["created_at"])
    assert proofs.run_once(found) == item["id"]
    after = store.obligation(item["id"])
    assert after["timing_known"] is known
    if known:
        put_down = first_seen - timedelta(seconds=50)
        assert parse_stamp(after["created_at"]) == put_down
        assert parse_stamp(after["due_at"]) == put_down + timedelta(minutes=90)
        [event] = [e for e in after["events"] if e["event"] == "putdown_found"]
        assert event["data"] == {"first_seen_at": item["created_at"]}
    else:
        assert after["created_at"] == item["created_at"] and after["due_at"] is None


def test_short_deadline_can_retry_with_new_recording_but_stops_after_the_sample_window(store, media):
    store.set_settings({"deadline_minutes": 1})
    logged = utcnow() - timedelta(minutes=20)
    first = logged + timedelta(minutes=1)
    item = store.create_obligation(None, [{"kind": "cup", "quantity": 1}], candidate=True, source="vision",
                                   at=logged, box=BOX)
    oid = item["id"]
    media.save_snapshot(oid, jpeg((90, 90, 90)), LATE, at=first, capture={"box": BOX})
    proofs = Proofs(store.root, store, media)
    reason = "not enough footage of the dish after the camera logged it"
    def find(*_args, **_kw):
        return reason

    proofs.run_once(find, now=first)
    row = store.conn.execute("SELECT status,data FROM proofs WHERE obligation_id=?", (oid,)).fetchone()
    assert row["status"] == "waiting" and json.loads(row["data"])["reason"] == reason
    later = logged + timedelta(minutes=16)
    assert proofs.candidate(later) is None
    media.save_snapshot(oid, jpeg((95, 95, 95)), LATE, at=later, capture={"box": BOX})
    assert proofs.run_once(find, now=later) == oid
    assert store.conn.execute("SELECT status FROM proofs WHERE obligation_id=?", (oid,)).fetchone()[0] == "untraced"


def test_only_eligible_legacy_gap_failures_get_one_new_attempt(store, media):
    from wash_dishes.putdown import JOURNAL_ARRIVAL_GAP

    worker = Proofs(store.root, store, media)
    ids = [late_dish(store, media)["id"] for _ in range(4)]
    for oid, status, reason in zip(ids, ["untraced", "untraced", "vetoed", "untraced"],
                                   [JOURNAL_ARRIVAL_GAP, "dish was washed", JOURNAL_ARRIVAL_GAP, JOURNAL_ARRIVAL_GAP]):
        with store.conn:
            store.conn.execute("INSERT INTO proofs VALUES(?,?,?,?)",
                               (oid, status, stamp(), json.dumps({"reason": reason, "gap_search_checked": True})))
    seen(store, ids[3], 60)
    assert worker.progress()["checking"] == 1
    assert worker.run_once(lambda *_a, **_kw: JOURNAL_ARRIVAL_GAP) == ids[0]
    assert Proofs(store.root, store, media).candidate() is None


def test_prior_file_boundary_rejection_gets_one_automatic_retry(store, media):
    reason = "the recording has a gap while tracing the dish backwards"
    worker = Proofs(store.root, store, media)
    oid = late_dish(store, media)["id"]
    with store.conn:
        store.conn.execute("INSERT INTO proofs VALUES(?,?,?,?)", (
            oid, "untraced", stamp(), json.dumps({"reason": reason, "gap_search_checked": True, "stored_checked": True}),
        ))
    assert worker.progress()["checking"] == 1
    assert worker.run_once(lambda *_a, **_kw: reason) == oid
    assert Proofs(store.root, store, media).candidate() is None


def test_old_alternate_search_gets_a_recorded_replay_attempt(store, media):
    from wash_dishes.putdown import NO_ARRIVAL_VIEWS

    worker = Proofs(store.root, store, media)
    oid = late_dish(store, media)["id"]
    with store.conn:
        store.conn.execute("INSERT INTO proofs VALUES(?,?,?,?)", (
            oid, "searching", stamp(), json.dumps({"reason": NO_ARRIVAL_VIEWS, "box": BOX, "cursor": 100, "floor": 1}),
        ))

    assert worker.run_once(found) == oid
    assert store.conn.execute("SELECT status FROM proofs WHERE obligation_id=?", (oid,)).fetchone()[0] == "review"


def test_dishes_without_a_visible_put_down_are_never_shown_or_retried(store, media):
    proofs = Proofs(store.root, store, media)
    untraced = late_dish(store, media)
    assert proofs.run_once(lambda *args, **kwargs: None) == untraced["id"]
    assert proofs.run_once(found) is None
    assert proofs.items() == []


def test_naming_puts_the_name_on_a_new_picture_and_rejecting_removes_it(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    proofs.run_once(found)
    review_passes(store)
    unnamed, before = proofs.items()[0], proofs.image(item["id"])
    sam = store.add_resident("Sam")["id"]
    store.action(item["id"], "confirm", resident_id=sam)
    named = proofs.items()[0]
    assert named["resident_name"] == "Sam" and named["image_url"] != unnamed["image_url"]
    assert proofs.image(item["id"]) != before
    proofs.reject(item["id"])
    assert proofs.items() == []


def test_proof_api_lists_serves_and_rejects(authenticated):
    client = authenticated
    runtime = client.app.state.runtime
    item = late_dish(runtime.store, runtime.media)
    runtime.proofs.run_once(found)
    review_passes(runtime.store)
    data = client.get("/api/proofs").json()
    assert [p["id"] for p in data["items"]] == [item["id"]]
    image = client.get(data["items"][0]["image_url"])
    assert image.headers["content-type"] == "image/jpeg" and "max-age" in image.headers["cache-control"]
    assert client.post(f"/api/proofs/{item['id']}/reject").status_code == 200
    assert client.get("/api/proofs").json()["items"] == []
    assert client.get(f"/api/proofs/{item['id']}/image").status_code == 404


def test_check_rejection_stores_reason(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    proofs.run_once(found, check=lambda *_: "the spot is hidden in the before picture")
    row = store.conn.execute('SELECT * FROM proofs').fetchone()
    assert row['status'] == 'untraced'
    assert json.loads(row['data'])['reason'] == 'the spot is hidden in the before picture'
    assert proofs.items() == []
    assert not (proofs.dir / str(item['id'])).exists()


def test_the_checkers_chosen_picture_replaces_the_finders(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    chosen = {'at': utcnow().timestamp() - 8000, 'jpeg': jpeg((10, 80, 120)), 'person_box': [.1, .2, .3, .4]}
    proofs.run_once(found, check=lambda *_: {'putting': chosen, 'checks': {'probe': .85}})
    data = json.loads(store.conn.execute('SELECT data FROM proofs').fetchone()[0])
    assert data['checks'] == {'probe': .85} and data['person_box'] == chosen['person_box']
    assert (proofs.dir / str(item['id']) / 'putting.jpg').read_bytes() == chosen['jpeg']


def test_a_dish_whose_footage_cannot_be_read_does_not_hold_up_the_next(store, media):
    proofs = Proofs(store.root, store, media)
    stuck, nxt = late_dish(store, media), late_dish(store, media)
    def find(box, logged, until, **kwargs):
        if not tried:
            tried.append(1)
            raise OSError('segment unreadable')
        return found(box, logged, until)
    tried = []
    assert proofs.run_once(find) == stuck['id']
    assert proofs.run_once(find) == nxt['id']
    statuses = dict(store.conn.execute('SELECT obligation_id, status FROM proofs').fetchall())
    assert statuses == {stuck['id']: 'untraced', nxt['id']: 'review'}


def test_waiting_needs_new_late_photo_and_delay_then_reuses_trace_after_restart(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    now = utcnow()
    traces, checked = [], []
    def find(*args, **kwargs):
        traces.append(args)
        return found(*args) | {'method': 'journal', 'putting_action': 'left it behind'}
    def check(oid, trace, late, box, late_box):
        checked.append((trace, late))
        return {'status': 'waiting', 'reason': 'someone is still at the dish', 'checks': {'busy': True}}
    proofs.run_once(find, now=now, check=check)
    assert len(traces) == 1 and proofs.items() == []
    assert proofs.run_once(find, now=now+timedelta(minutes=6)) is None
    fresh = jpeg((20, 30, 40))
    moved = [.5, .6, .1, .1]
    with store.lock, store.conn:
        store.conn.execute('UPDATE obligations SET box=? WHERE id=?', (json.dumps(moved), item['id']))
    media.save_snapshot(item['id'], fresh, LATE, at=now+timedelta(minutes=1), capture={'box': moved})
    assert proofs.run_once(find, now=now+timedelta(minutes=2)) is None
    proofs = Proofs(store.root, store, media)
    def accept(oid, trace, late, box, late_box):
        assert trace['left']['jpeg'] == checked[0][0]['left']['jpeg']
        assert late == fresh
        assert box == BOX and late_box == moved
        return {'checks': {'busy': False}}
    proofs.run_once(find, now=now+timedelta(minutes=6), check=accept)
    assert len(traces) == 1
    review_passes(store)
    assert len(proofs.items(now+timedelta(minutes=6))) == 1
    assert (proofs.dir / str(item['id']) / 'late.jpg').read_bytes() == fresh
    saved = json.loads(store.conn.execute('SELECT data FROM proofs WHERE obligation_id=?', (item['id'],)).fetchone()[0])
    assert saved['method'] == 'journal' and saved['left_behind'] is True  # the caption survives the retry


def test_newest_matching_photo_is_checked_even_if_older_one_was_clear(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    newest = jpeg((15, 50, 90))
    media.save_snapshot(item['id'], newest, LATE, capture={'box': BOX})
    def check(oid, found, late, box, late_box):
        assert late == newest
        return {'status': 'waiting', 'reason': 'someone is still at the dish'}
    proofs.run_once(found, check=check)
    assert proofs.items() == []


def test_retry_capture_requires_fresh_match_and_saves_only_one_photo(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    now = utcnow()
    proofs.run_once(found, now=now, check=lambda *_: {'status': 'waiting', 'reason': 'still in use'})
    at = now+timedelta(minutes=6)
    current = {'obligation_id': item['id'], 'box': BOX, 'role': 'dirty', 'last_seen_at': stamp(at)}
    assert proofs.refresh_waiting(jpeg((20, 20, 20)), [current], at) == 0
    store.record_seen(item['id'], at)
    assert proofs.refresh_waiting(jpeg((20, 20, 20)), [current | {'last_seen_at': stamp(now)}], at) == 0
    assert proofs.refresh_waiting(jpeg((20, 20, 20)), [current | {'role': 'clean'}], at) == 0
    assert proofs.refresh_waiting(jpeg((20, 20, 20)), [current], at) == 1
    assert proofs.refresh_waiting(jpeg((20, 20, 20)), [current], at) == 0
    assert proofs.candidate(at)['late_at'] == stamp(at)


def test_items_contract_and_batched_identity_basis(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    proofs.run_once(found)
    calls = []
    def basis(ids):
        calls.append(ids)
        return {item['id']: 'same outfit as earlier'}
    store.suggestion_basis = basis
    review_passes(store)
    [shown] = proofs.items()
    assert calls == [[item['id']]]
    assert set(shown) == {'id', 'dish', 'location', 'put_down_at', 'late_at', 'resident_id', 'resident_name',
                          'guess_id', 'guess_name', 'image_url', 'guess_basis', 'claims'}
    assert [claim['kind'] for claim in shown['claims']] == ['before', 'context', 'presence', 'late']
    assert shown['guess_basis'] == 'same outfit as earlier'
    from wash_dishes.collage import VERSION
    assert shown['image_url'].endswith(f'.{VERSION}')


def test_reject_validates_reason_and_not_a_dish_uses_review_dismissal(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    proofs.run_once(found, check=lambda *_: {'checks': {'left_embedding': [1., 0.]}})
    with pytest.raises(ValueError):
        proofs.reject(item['id'], 'anything')
    review_passes(store)
    proofs.reject(item['id'], 'not_a_dish')
    record = store.obligation(item['id'])
    assert record['lifecycle'] == 'dismissed' and record['reason'] == 'Not a dish'
    event = store.conn.execute("SELECT data FROM events WHERE event='dismiss' AND obligation_id=?", (item['id'],)).fetchone()
    assert json.loads(event[0])['note'] == 'Not a dish'
    with pytest.raises(LookupError):
        proofs.reject(item['id'])


def test_a_picked_up_dish_leaves_the_page_at_once_and_returns_if_seen_again(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    proofs.run_once(found)
    review_passes(store)
    assert [p["id"] for p in proofs.items()] == [item["id"]]
    store.event("dish_picked_up", "Cup picked up from Dining table", item["id"])
    assert proofs.items() == []
    seen(store, item["id"], -1)   # an arm over the cup read as a pickup; the camera sees it there again
    assert [p["id"] for p in proofs.items()] == [item["id"]]


def test_only_a_dish_older_than_the_journal_goes_back_to_the_patch_search(authenticated, monkeypatch):
    from wash_dishes import runtime as module
    runtime = authenticated.app.state.runtime
    monkeypatch.setattr(module, 'find_putdown', lambda *args, **kwargs: 'patch search')
    for journal, expected in ((module.JOURNAL_TOO_NEW, 'patch search'), ('a recording gap', 'a recording gap')):
        monkeypatch.setattr(module, 'find_putdown_journal', lambda *args, **kwargs: journal)
        assert runtime._find_putdown(BOX, 0.0, 1.0) == expected


def test_already_there_retries_before_rejected_before_and_checks_the_new_trace(store, media):
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    calls, checked = [], []
    def find(box, logged, until, *, earlier_than=None, deadline=None):
        calls.append((logged, until, earlier_than, deadline))
        return found(box, logged if earlier_than is None else earlier_than - 100, until) | {'method': 'journal'}
    def check(oid, trace, *args):
        checked.append(trace)
        return 'dish already there in the before picture' if len(checked) == 1 else {'checks': {'verified': True}}
    proofs.run_once(find, check=check)
    assert len(calls) == len(checked) == 2
    assert calls[1][:2] == calls[0][:2]  # Logging and late evidence stay anchored to this dish.
    assert calls[1][2] == checked[0]['before']['at']
    assert calls[1][3] == calls[0][3]
    data = json.loads(store.conn.execute('SELECT data FROM proofs WHERE obligation_id=?', (item['id'],)).fetchone()[0])
    assert data['putting_at'] == checked[1]['putting']['at']
    assert data['checks'] == {'verified': True} and data['method'] == 'journal'
    review_passes(store)
    assert len(proofs.items()) == 1


@pytest.mark.parametrize('reason', [
    'someone is handling something over the spot in the before picture',
    'things around the dish changed too: it was uncovered, not put down',
    'no picture shows a person at the dish without their body hiding it',
    'a different dish is in that spot later',
    'dish already there in the before picture (uncertain)',
])
def test_other_rejections_never_retry(store, media, reason):
    proofs = Proofs(store.root, store, media)
    late_dish(store, media)
    calls = []
    def find(*args, **kwargs):
        calls.append(kwargs)
        return found(*args)
    proofs.run_once(find, check=lambda *_: reason)
    assert len(calls) == 1 and proofs.items() == []
    assert json.loads(store.conn.execute('SELECT data FROM proofs').fetchone()[0])['reason'] == reason


def test_already_there_uses_the_shared_budget_with_strictly_earlier_attempts(store, media, monkeypatch):
    from wash_dishes import proofs as module
    clock = [0.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    proofs = Proofs(store.root, store, media)
    late_dish(store, media)
    calls, checks = [], []
    def find(box, logged, until, *, earlier_than=None, deadline=None):
        calls.append(earlier_than)
        clock[0] += module.TRACE_SECONDS / 4
        return found(box, logged if earlier_than is None else earlier_than, until)
    def check(*args):
        checks.append(args)
        return module.ALREADY_THERE
    proofs.run_once(find, check=check)
    assert len(calls) == 4 and len(checks) == 3  # no unchecked result after the deadline
    assert calls[3] < calls[2] < calls[1]
    assert proofs.items() == []
    assert 'time budget' in json.loads(store.conn.execute('SELECT data FROM proofs').fetchone()[0])['reason']


def test_genuine_arrival_after_three_rejected_episodes_can_still_make_a_proof(store, media):
    from wash_dishes.proofs import ALREADY_THERE
    proofs = Proofs(store.root, store, media)
    late_dish(store, media)
    calls = []
    def find(box, logged, until, *, earlier_than=None, **kwargs):
        calls.append(earlier_than)
        return found(box, logged if earlier_than is None else earlier_than, until)
    proofs.run_once(find, check=lambda *_: ALREADY_THERE if len(calls) <= 3 else {})
    review_passes(store)
    assert len(calls) == 4 and len(proofs.items()) == 1


@pytest.mark.parametrize('candidate_only', [False, True])
def test_retry_cannot_reuse_same_or_later_arrival_even_as_an_alternate(store, media, candidate_only):
    from wash_dishes.proofs import ALREADY_THERE
    proofs = Proofs(store.root, store, media)
    late_dish(store, media)
    checks = []
    def find(box, logged, until, *, earlier_than=None, deadline=None):
        trace = found(box, logged if earlier_than is None else earlier_than, until)
        if earlier_than is not None:
            repeated = trace['putting'] | {'at': earlier_than}  # Exclusive, including exact equality.
            if candidate_only:
                trace['candidates'] = [repeated]
            else:
                trace['putting'] = repeated
        return trace
    def check(*args):
        checks.append(args)
        return ALREADY_THERE if len(checks) == 1 else {}
    proofs.run_once(find, check=check)
    assert len(checks) == 1 and proofs.items() == []
    assert json.loads(store.conn.execute('SELECT data FROM proofs').fetchone()[0])['reason'] == 'the finder did not return an earlier arrival'


@pytest.mark.parametrize('expires_in', ['finder', 'checker'])
def test_shared_deadline_stops_work_and_never_saves_an_unchecked_trace(store, media, monkeypatch, expires_in):
    from wash_dishes import proofs as module
    clock = [0.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    proofs = Proofs(store.root, store, media)
    late_dish(store, media)
    calls, checks = [], []
    def find(*args, deadline=None, **kwargs):
        calls.append(deadline)
        if expires_in == 'finder':
            clock[0] = deadline
        return found(*args)
    def check(*args):
        checks.append(args)
        clock[0] = calls[-1]
        return module.ALREADY_THERE
    proofs.run_once(find, check=check)
    assert len(calls) == 1 and len(checks) == (expires_in == 'checker')
    assert proofs.items() == []
    assert 'time budget' in json.loads(store.conn.execute('SELECT data FROM proofs').fetchone()[0])['reason']


def test_retry_waiting_keeps_earlier_trace_and_reuses_it_with_new_late_photo(store, media):
    from wash_dishes.proofs import ALREADY_THERE
    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    now = utcnow()
    calls, checks = [], []
    def find(box, logged, until, *, earlier_than=None, **kwargs):
        calls.append(earlier_than)
        return found(box, logged if earlier_than is None else earlier_than, until) | {'method': 'journal', 'putting_action': 'left it behind'}
    def check(oid, trace, *args):
        checks.append(trace)
        return ALREADY_THERE if len(checks) == 1 else {'status': 'waiting', 'reason': 'still busy'}
    proofs.run_once(find, check=check, now=now)
    assert len(calls) == 2 and proofs.items() == []
    media.save_snapshot(item['id'], jpeg((9, 8, 7)), LATE, at=now + timedelta(minutes=1), capture={'box': BOX})
    proofs = Proofs(store.root, store, media)
    proofs.run_once(find, check=lambda *_: {}, now=now + timedelta(minutes=6))
    review_passes(store)
    assert len(calls) == 2 and len(proofs.items(now + timedelta(minutes=6))) == 1
    data = json.loads(store.conn.execute('SELECT data FROM proofs').fetchone()[0])
    assert data['putting_at'] == checks[1]['putting']['at']
    assert data['method'] == 'journal' and data['left_behind'] is True


def test_runtime_passes_cutoff_and_shared_budget_through_journal_and_only_allowed_fallback(authenticated, monkeypatch):
    from wash_dishes import runtime as module
    runtime = authenticated.app.state.runtime
    calls = []
    def journal(*args, **kwargs):
        calls.append(('journal', args, kwargs))
        return module.JOURNAL_TOO_NEW
    def patch(*args, **kwargs):
        calls.append(('patch', args, kwargs))
        return 'no earlier patch arrival'
    monkeypatch.setattr(module, 'find_putdown_journal', journal)
    monkeypatch.setattr(module, 'find_putdown', patch)
    assert runtime._find_putdown(BOX, 100, 200, earlier_than=50, deadline=999) == 'no earlier patch arrival'
    assert [call[0] for call in calls] == ['journal', 'patch']
    assert all(call[2]['earlier_than'] == 50 and call[2]['deadline'] == 999 for call in calls)


def test_retry_reason_matches_the_real_checker_contract():
    from test_proof_checks import BOX, FOUND, LATE, LEFT, PERSON, PUTTING, Verifier

    from wash_dishes.proof_checks import ProofChecker
    from wash_dishes.proofs import ALREADY_THERE
    check = ProofChecker(lambda raw, box: [{'kind': 'person', 'box': PERSON}] if raw == PUTTING else [],
                         Verifier(), lambda _: {'label': 'soda can', 'margin': -.1})
    already = FOUND | {'before': {'at': 10, 'jpeg': LEFT}}
    assert check(1, already, LATE, BOX, None) == ALREADY_THERE


def test_a_late_dish_with_no_proof_is_listed_until_it_is_gone_or_proved(store, media):
    # 2026-10-23: four dishes sat out past their deadline with no proof, and the page said one was out.
    proofs = Proofs(store.root, store, media)
    untraced, traced = late_dish(store, media), late_dish(store, media)
    store.create_obligation(None, [{"kind": "bowl", "quantity": 1}], candidate=True, source="vision", box=BOX)  # not due yet
    late_dish(store, media, seen_minutes_ago=45)  # not seen lately
    assert [p["id"] for p in proofs.out_items()] == [untraced["id"], traced["id"]]
    assert proofs.run_once(lambda *args, **kwargs: None) == untraced["id"]
    assert proofs.run_once(found) == traced["id"]
    review_passes(store)
    [out] = proofs.out_items()
    assert out["id"] == untraced["id"] and out["resident_name"] is None and out["timing_known"]
    assert [p["id"] for p in proofs.items()] == [traced["id"]]
    assert proofs.out_image(untraced["id"]).startswith(b"\xff\xd8")
    store.event("dish_picked_up", "Cup picked up from Dining table", untraced["id"])
    assert proofs.out_items() == []
    with pytest.raises(LookupError):
        proofs.out_image(untraced["id"])


def test_naming_or_dismissing_a_still_out_dish_changes_its_card(authenticated):
    client = authenticated
    runtime = client.app.state.runtime
    named, wrong = late_dish(runtime.store, runtime.media), late_dish(runtime.store, runtime.media)
    sam = runtime.store.add_resident("Sam")["id"]
    before = {p["id"]: p for p in client.get("/api/proofs").json()["out"]}
    image = client.get(before[named["id"]]["image_url"])
    assert image.headers["content-type"] == "image/jpeg" and "max-age" in image.headers["cache-control"]
    client.post(f"/api/obligations/{named['id']}/action", json={"action": "confirm", "resident_id": sam, "note": "Named from the still-out photo"})
    client.post(f"/api/obligations/{wrong['id']}/action", json={"action": "dismiss", "note": "Not a dish"})
    [after] = client.get("/api/proofs").json()["out"]
    assert after["id"] == named["id"] and after["resident_name"] == "Sam"
    assert after["image_url"] != before[named["id"]]["image_url"]
    assert client.get(after["image_url"]).status_code == 200
    assert client.get(before[wrong["id"]]["image_url"]).status_code == 404


def test_home_exposes_failed_search_without_promising_person_or_current_count(authenticated):
    runtime = authenticated.app.state.runtime
    item = late_dish(runtime.store, runtime.media)
    runtime.proofs.run_once(lambda *args, **kwargs: "the recording has a gap while tracing the dish backwards")
    data = authenticated.get('/api/proofs').json()
    assert data['items'] == [] and data['checking'] == 0
    assert data['kitchen'] == {'available': False, 'counts': None, 'observed_at': None}
    assert data['deadline_minutes'] == runtime.store.settings()['deadline_minutes']
    [out] = data['out']
    assert out['id'] == item['id'] and out['resident_name'] is None
    assert out['search_status'] == 'untraced'
    assert out['search_reason'] == 'the recording has a gap while tracing the dish backwards'
    assert out['stages'] == []


def test_search_eligibility_uses_configured_retention_instead_of_the_old_twenty_hour_cutoff(store, media):
    item = late_dish(store, media)
    at = utcnow()
    with store.conn:
        store.conn.execute('UPDATE obligations SET created_at=?,due_at=? WHERE id=?',
                           (stamp(at-timedelta(hours=30)), stamp(at-timedelta(hours=28)), item['id']))
    proofs = Proofs(store.root, store, media)
    assert proofs.candidate(at)['id'] == item['id']  # default recording retention is 120 h
    store.set_settings({'buffer_hours': 24})
    assert proofs.candidate(at) is None
    assert proofs.progress(at)['checking'] == 0


def test_house_review_exclusions_remove_shareable_proofs_until_undone(authenticated):
    from wash_dishes import ledger
    client = authenticated
    runtime = client.app.state.runtime
    item = late_dish(runtime.store, runtime.media)
    person = runtime.store.add_resident('Sam')
    runtime.proofs.run_once(found)
    runtime.store.action(item['id'], 'confirm', resident_id=person['id'])
    review_passes(runtime.store)
    assert ledger.tally(runtime.store)[0]['count'] == 1
    visit = next(v for v in client.get('/api/league/week').json()['visits'] if item['id'] in v['dish_ids'])
    for verdict in ('clean', 'not_dish'):
        assert client.post(f"/api/league/visits/{visit['id']}/verdict", json={'verdict': verdict}).status_code == 200
        assert client.get('/api/proofs?ready_only=true').json()['items'] == []
        assert ledger.tally(runtime.store)[0]['count'] == 0
        assert client.get(f"/api/proofs/{item['id']}/image").status_code == 404
        assert client.post(f"/api/league/visits/{visit['id']}/undo-verdict").status_code == 200
        assert len(client.get('/api/proofs?ready_only=true').json()['items']) == 1


class FakeJudge:
    """Stands in for the vision-language model: 'using' scores handed out in frame order, or a NaN failure."""

    def __init__(self, using=(0.95, 0.95), broken=False, head=True):
        self.scores, self.broken, self.seen = list(using), broken, []
        self.head = {"threshold": 0.9, "min_frames": 2} if head else None

    def using(self, image):
        if self.broken:
            raise ValueError("The model returned NaN.")
        self.seen.append(image.size)
        return self.scores[len(self.seen) - 1]


def footage(*times, asked=None):
    """Frames with someone in reach of the dish at these seconds after the before picture."""
    def moments(box, t0, t1):
        if asked is not None:
            asked.append((t0, t1))
        return [{"at": t0 + dt, "person_box": [0.1 * i, 0.1, 0.2, 0.5], "jpeg": jpeg((90, 90, 90)),
                 "track": (1, 1, 0), "item_span": [t0, t1]}
                for i, dt in enumerate(times)]
    return moments


def test_held_proofs_need_two_pictures_of_someone_using_the_dish(store, media):
    from wash_dishes.proof_review import review
    proofs = Proofs(store.root, store, media)
    used, moved, nobody = late_dish(store, media), late_dish(store, media), late_dish(store, media)
    for _ in range(3):
        oid = proofs.run_once(found)
        (proofs.dir / str(oid) / 'left.jpg').write_bytes(jpeg((90, 90, 90)))
    assert proofs.items() == []
    assert len(proofs.out_items()) == 3
    store.set_suggestion(used["id"], store.add_resident("Casey")["id"], 0.5)
    assert store.obligation(used["id"])["suggested_resident_id"] is not None

    # A broken run, or one with no adopted head, neither publishes nor discards anything.
    for judge in (FakeJudge(broken=True), FakeJudge(head=False)):
        assert all("error" in r for r in review(store.root, store, judge, footage(5, 30)))
    assert proofs.items() == [] and len(proofs.out_items()) == 3

    def judged(oid, judge, moments):
        """Review with only this proof held."""
        with store.lock, store.conn:
            store.conn.execute("UPDATE proofs SET status='held' WHERE status='review' AND obligation_id!=?", (oid,))
        [result] = review(store.root, store, judge, moments)
        with store.lock, store.conn:
            store.conn.execute("UPDATE proofs SET status='review' WHERE status='held'")
        return result

    # Three frames: one clear use, a second 1 s later (the same moment), a third 40 s on.
    asked = []
    passed = judged(used["id"], FakeJudge(using=[0.97, 0.99, 0.92]), footage(5, 6, 45, asked=asked))
    data = json.loads(store.conn.execute("SELECT data FROM proofs WHERE obligation_id=?", (used["id"],)).fetchone()[0])
    assert passed["status"] == "ready" and passed["scores"]["using"] == [0.99, 0.92]
    assert asked == [(data["before_at"], data["late_at"])]
    assert data["using_at"] == [data["before_at"] + 6, data["before_at"] + 45]
    assert data["person_box"] == data["using_boxes"][-1] == [0.2, 0.1, 0.2, 0.5]
    assert (store.root / "proofs" / str(used["id"]) / "using2.jpg").exists()
    # The guess so far was of whoever put it down, who may only have moved it.
    assert store.obligation(used["id"])["suggested_resident_id"] is None
    assert [p["id"] for p in proofs.items()] == [used["id"]]
    assert proofs.image(used["id"]).startswith(b"\xff\xd8")

    # Clear use in one moment only is not enough.
    vetoed = judged(moved["id"], FakeJudge(using=[0.95, 0.96, 0.5]), footage(5, 7, 60))
    assert vetoed["status"] == "vetoed" and "only near it or moving it" in vetoed["reason"]
    assert judged(nobody["id"], FakeJudge(), footage())["reason"] == "nobody was near the dish in the footage"
    # A vetoed proof's dish keeps its still-out card and is never traced again.
    assert [p["id"] for p in proofs.items()] == [used["id"]]
    assert {moved["id"], nobody["id"]} <= {p["id"] for p in proofs.out_items()}
    assert proofs.run_once(found) is None


@pytest.mark.parametrize('data', [{}, {'review': {'passed': False}}, {'review': {'reason': 'no use seen'}}])
def test_no_proof_reaches_the_page_before_someone_is_seen_using_the_dish(store, media, data):
    proofs = Proofs(store.root, store, media)
    oid = late_dish(store, media)['id']
    proofs.run_once(found)
    assert proofs.items() == []
    with pytest.raises(sqlite3.IntegrityError, match='proof_review'):
        proofs._save(oid, 'ready', data)
    with pytest.raises(sqlite3.IntegrityError, match='proof_review'), store.conn:
        store.conn.execute("UPDATE proofs SET status='ready',data=? WHERE obligation_id=?", (json.dumps(data), oid))
    assert proofs.items() == []


def test_head_score_matches_a_logistic_model():
    from wash_dishes.proof_review import head_score
    head = {"mean": [1.0, 0.0], "scale": [2.0, 1.0], "coef": [1.0, -1.0], "intercept": 0.5}
    # z = [(3-1)/2, (1-0)/1] = [1, 1]; logit = 1 - 1 + 0.5
    assert abs(head_score(head, [3.0, 1.0]) - 1 / (1 + 2.718281828459045 ** -0.5)) < 1e-9


@pytest.mark.parametrize('variant,uses_originals', [
    ('valid', True), ('wrong_dish', False), ('expired', False), ('checker_rejects', False), ('primary_ready', False),
])
def test_original_inventory_frames_can_reopen_a_retained_failed_arrival(store, media, variant, uses_originals):
    from wash_dishes.proof_review import review
    from wash_dishes.putdown import UNSTABLE_ARRIVAL
    from wash_dishes.store import parse_stamp

    proofs = Proofs(store.root, store, media)
    item = late_dish(store, media)
    oid = item['id']
    logged = parse_stamp(item['created_at'])
    for label, stage, kind, seconds, colour in [
        ('Before it was put down', 'before', 'expected_position', -75, 50),
        ('Person near this dish; handling is unverified', 'using', 'candidate_item', -35, 100),
        ('Dish left unattended', 'leaving', 'candidate_item', 0, 150),
    ]:
        box = [.7,.7,.1,.1] if variant == 'wrong_dish' and stage == 'using' else BOX
        eid = media.save_snapshot(oid, jpeg((colour,20,20)), label, at=logged+timedelta(seconds=seconds),
                                  capture={'stage':stage, 'box_kind':kind, 'box':box})
        if variant == 'expired' and stage == 'using':
            with store.conn:
                store.conn.execute('update evidence set expired=1 where id=?', (eid,))
    with store.conn:
        store.conn.execute("insert into proofs values(?,'untraced',?,?)", (oid, stamp(), json.dumps({'reason':UNSTABLE_ARRIVAL})))
    calls = []
    def find(*args, **kwargs):
        calls.append('finder')
        if variant == 'primary_ready':
            return found(*args, **kwargs) | {'method': 'journal'}
        return UNSTABLE_ARRIVAL
    def check(_, panels, late, box, late_box):
        assert late.startswith(b'\xff\xd8') and box == late_box == BOX
        calls.append('exact check')
        return 'dish already there in the before picture' if variant == 'checker_rejects' else {}
    assert proofs.run_once(find, check=check) == oid
    row = store.conn.execute('select status,data from proofs where obligation_id=?', (oid,)).fetchone()
    if variant == 'primary_ready':
        assert calls == ['finder','exact check'] and row['status'] == 'review'
        assert json.loads(row['data'])['method'] == 'journal'
    elif uses_originals:
        assert calls == ['finder','exact check'] and row['status'] == 'review'
        data = json.loads(row['data'])
        assert data['method'] == 'saved_inventory' and data['left_at'] == logged.timestamp()
        assert proofs.items() == []
        # A different, shorter visit cannot inherit the original after-deadline photo.
        def brief_visit(box, first, last):
            return [frame | {'item_span': [first, logged.timestamp() + 1]}
                    for frame in footage(5, 12)(box, first, last)]
        assert review(store.root, store, FakeJudge(), brief_visit)[0]['status'] == 'vetoed'
        assert not proofs.items()
    else:
        assert calls == (['finder','exact check'] if variant=='checker_rejects' else ['finder'])
        assert row['status'] == 'untraced' and proofs.candidate() is None
