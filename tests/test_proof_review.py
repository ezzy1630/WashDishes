import io
import json
from datetime import timedelta

import pytest
from test_house_investigations import BOX, kitchen, record
from test_proofs import FakeJudge

from wash_dishes.journal import Journal
from wash_dishes.proof_review import UNLINKED, footage_moments, review
from wash_dishes.proofs import Proofs
from wash_dishes.store import utcnow

FIRST_COOK = [.11, .22, .16, .43]
SECOND_COOK = [.27, .21, .18, .48]
MOVER = [.272, .22, .18, .43]


def dish(box=BOX):
    return {'kind': 'pan', 'score': .9, 'box': box}


def actor(box, track):
    return {'kind': 'person', 'score': .9, 'box': box, 'track_id': track}


def snap(*positions):
    encoded = io.BytesIO()
    kitchen(positions=positions).save(encoded, format='JPEG')
    return encoded.getvalue()


def obligation(store, media, at, late):
    item = store.create_obligation(None, [{'kind': 'pan', 'quantity': 1}], candidate=True,
                                   source='vision', at=at, box=BOX, location='Counter')
    media.save_snapshot(item['id'], snap(BOX), 'Matching dish still visible after the deadline',
                        at=late, capture={'box': BOX})
    with store.lock, store.conn:
        store.conn.execute('UPDATE obligations SET last_seen_at=? WHERE id=?', (late.isoformat(), item['id']))
    return item['id']


def source_recording(media, start):
    for i in range(4):
        record(media.buffer / f'1793747900984577979-{i:06}.ts', start + (i + 1) * 10, [[BOX]])


@pytest.mark.parametrize('break_at', [None, 'miss', 'gap', 'overlap', 'tracked_overlap', 'changed_id'])
def test_worker_only_links_actor_across_unique_consecutive_observations(store, media, break_at):
    store.set_settings({"deadline_minutes": 1})
    now = utcnow()
    start = int(now.timestamp()) - 240
    source_recording(media, start)
    oid = obligation(store, media, now - timedelta(hours=3), now - timedelta(minutes=1))
    proofs = Proofs(store.root, store, media, review=True)
    before = {'at': start + 1, 'jpeg': snap()}
    left = {'at': start + 2, 'jpeg': snap(BOX)}
    proofs.run_once(lambda *_a, **_kw: {'before': before, 'putting': left, 'left': left, 'method': 'journal'})
    with Journal(store.root / 'journal.db') as journal:
        for second in range(1, 21):
            if second == 10 and break_at == 'gap':
                continue
            person_id = (10 if second < 10 else 20 if second > 10 else None) if break_at == 'changed_id' else None
            if break_at == 'tracked_overlap':
                person_id = 10
            detections = [dish(), actor(SECOND_COOK, person_id)]
            if second == 10:
                if break_at == 'miss':
                    detections.pop()
                if break_at in ('overlap', 'tracked_overlap'):
                    # Outside reach of the pan, but could become the overlapping person in the next observation.
                    detections.append(actor([.31, .21, .15, .48], 20 if person_id else None) | {'score': .27})
            journal.record(start + second, detections)

        frames = footage_moments(journal, media.buffer)(BOX, start + 1, now.timestamp())
        judge = FakeJudge(using=[.97 if round(f['at'] - start) in (6, 15) else .03 for f in frames])
        [verdict] = review(store.root, store, judge, lambda *_: frames)

    assert verdict['passed'] is (break_at is None), verdict
    row = store.conn.execute('SELECT status,data FROM proofs WHERE obligation_id=?', (oid,)).fetchone()
    if break_at is None:
        assert row['status'] == 'ready'
        assert [round(at - start) for at in json.loads(row['data'])['using_at']] == [6, 15]
    else:
        assert row['status'] == 'vetoed'
        assert not (proofs.dir / str(oid) / 'using1.jpg').exists()


@pytest.mark.parametrize('one_later_use,swap,earlier_candidate,should_publish',
                         [(False, False, False, True), (True, False, False, False),
                          (False, True, False, False), (False, False, True, False)])
def test_proof_worker_requires_same_user_and_item_after_handoff(store, media, one_later_use, swap, earlier_candidate,
                                                               should_publish):
    store.set_settings({"deadline_minutes": 1})
    now = utcnow()
    start = int(now.timestamp()) - 240
    source_recording(media, start)
    oid = obligation(store, media, now - timedelta(hours=3), now - timedelta(minutes=1))
    proofs = Proofs(store.root, store, media, review=True)
    before = {'at': start + 1, 'jpeg': snap()}
    left = {'at': start + 2, 'jpeg': snap(BOX)}
    method = 'earlier_clear_sighting' if earlier_candidate else 'journal'
    proofs.run_once(lambda *_a, **_kw: {'before': before, 'putting': left, 'left': left, 'method': method})
    with Journal(store.root / 'journal.db') as journal:
        for second in range(1, 30):
            person = (actor(FIRST_COOK, 10) if second < 11 else actor(SECOND_COOK, 20)
                      if second < 23 else actor(MOVER, 30))
            detections = [dish(), person]
            if swap and second == 16:
                # Another pan overlaps the contact region during the second cook's visit.
                detections.append(dish([.31, .4, .13, .22]))
            journal.record(start + second, detections)
        source = footage_moments(journal, media.buffer)
        frames = source(BOX, start + 1, now.timestamp())
        scores = [(.97 if f['at'] - start < 11 or
                   (11 <= f['at'] - start < 23 and (not one_later_use or 12 <= f['at'] - start < 13))
                   else .03) for f in frames]
        judge = FakeJudge(using=scores)
        judge.head['min_frames'] = 3
        [verdict] = review(store.root, store, judge, lambda *_: frames)

    assert verdict['passed'] is should_publish, verdict
    row = store.conn.execute('SELECT status,data FROM proofs WHERE obligation_id=?', (oid,)).fetchone()
    saved = json.loads(row['data'])
    if should_publish:
        assert row['status'] == 'ready'
        assert all(11 <= at - start < 23 for at in saved['using_at'])
        assert saved['using_boxes'] == [SECOND_COOK, SECOND_COOK]
        assert saved['using_dish_boxes'] == [BOX, BOX]
        assert proofs.image(oid).startswith(b'\xff\xd8')
    else:
        assert row['status'] == 'vetoed' and saved['reason'] == UNLINKED
        assert 'using_at' not in saved and not (proofs.dir / str(oid) / 'using1.jpg').exists()


@pytest.mark.parametrize("case", ["one move", "two moves", "no source", "later reach", "later gap"])
def test_moved_proof_only_names_the_source_user_with_continuous_evidence(store, media, monkeypatch, case):
    from wash_dishes.proof_move import LATER_HANDLING, UNRESOLVED_MOVE, MoveOrigin
    from wash_dishes import proof_review

    store.set_settings({"deadline_minutes": 1})
    now = utcnow()
    start = int(now.timestamp()) - 200
    late = now - timedelta(seconds=100)
    oid = obligation(store, media, now - timedelta(minutes=4), late)
    proofs = Proofs(store.root, store, media)
    source_box = [.05, .58, .09, .08]
    cook = [.05, .40, .065, .20]
    after = {'at': start + 30, 'jpeg': snap(BOX), 'person_box': MOVER}
    finder = lambda *_a, **_kw: {
        'before': {'at': start + 26, 'jpeg': snap()},
        'putting': after | {'at': start + 29}, 'left': after,
    }
    picked = []
    proofs.run_once(finder, check=lambda *_: {"moved_arrival": True},
                    identify_selected=lambda *_args, **_kwargs: picked.append(MOVER))
    assert picked == []
    assert proofs.items() == []
    origin = MoveOrigin("stove", source_box, start + 21, start + 23, snap(source_box), start + 24)
    intermediate = MoveOrigin("shelf", [.19, .75, .1, .1], start + 27, start + 28, snap(BOX), start + 30)
    chain = [] if case == "no source" else [intermediate, origin] if case == "two moves" else [origin]
    source_jpeg = origin.jpeg

    def photos(_segments, times, *, deadline):
        return {at: (at, source_jpeg) for at in times}

    monkeypatch.setattr(proof_review, "recorded_photos", photos)
    monkeypatch.setattr(proof_review, "retained_segments", lambda _: [(start - 10, late.timestamp() + 1, None)])
    with Journal(store.root / 'journal.db') as journal:
        for second in range(1, 101):
            if case == "later gap" and 60 < second < 71:
                continue
            if second <= 21:
                detections = [dish(source_box)]
                if second > 2:
                    detections.append(actor(cook, 1))
            else:
                detections = [dish()]
                if case == "later reach" and second == 60:
                    detections.append(actor(MOVER, 2))
            journal.record(start + second, detections)
        moments = footage_moments(journal, media.buffer)
        assert review(store.root, store, FakeJudge(using=[]), moments) == []
        judge = FakeJudge(using=[.99] * 21)
        [verdict] = review(store.root, store, judge, moments, find_moved_origin=lambda *_: chain)
    row = store.conn.execute('SELECT status,data FROM proofs WHERE obligation_id=?', (oid,)).fetchone()
    data = json.loads(row['data'])
    if case in ("one move", "two moves"):
        assert row['status'] == 'ready'
        assert data['using_boxes'] == [cook, cook]
        assert data['using_dish_boxes'] == [source_box, source_box]
        assert max(data['using_at']) < origin.pickup_at
        assert data['before_at'] < min(data['using_at'])
        assert data['before_box'] == source_box
        assert (proofs.dir / str(oid) / 'before.jpg').read_bytes() == source_jpeg
        assert len(verdict["move_chain"]) == len(chain)
    else:
        assert row['status'] == 'vetoed'
        assert verdict['reason'] == (UNRESOLVED_MOVE if case == "no source" else LATER_HANDLING)
        assert 'using_at' not in data


def test_time_spread_reaches_the_late_part_of_a_long_crowded_visit():
    from wash_dishes.proof_checks import _crop, _image
    from wash_dishes.proof_review import MAX_FRAMES, _spread, judge_proof

    late = 5 * 3600
    # Reuse the same complete range of proposals without encoding thousands of JPEGs.
    encoded = snap(BOX)
    frames = (dict(at=at, track=(1, at // 20), person_box=SECOND_COOK, dish_box=BOX, jpeg=encoded)
              for at in range(0, late, 5))
    sampled = _spread(frames)
    assert len(sampled) == MAX_FRAMES and sampled[0]['at'] == 0 and sampled[-1]['at'] == late - 5
    judge = FakeJudge(using=[.96 if f['at'] >= late - 20 else .03 for f in sampled])
    judge.head['min_frames'] = 3
    requested = []
    result = judge_proof(judge, {'box': BOX, 'before_at': 0, 'late_at': late},
                         lambda box, start, end: requested.append((start, end)) or sampled,
                         reference=[_crop(_image(encoded), BOX)])
    assert requested == [(0, late)] and result['passed']
    assert all(f['at'] > 3 * 3600 for f in result['uses'])


def test_use_model_is_unnecessary_when_every_item_track_ends_before_the_left_photo(tmp_path):
    from wash_dishes.proof_review import Judge, judge_proof

    judge = Judge(tmp_path / 'unused-weights', {'threshold': .9, 'min_frames': 2})
    frames = [{'at': at, 'track': (1, 2), 'item_span': [5, 24]} for at in (9, 20)]
    data = {'box': BOX, 'before_at': 0, 'left_at': 38, 'late_at': 7240}
    result = judge_proof(judge, data, lambda *_: frames, reference=[object()])
    assert result['reason'] == UNLINKED and result['uses'] == []
    assert result['scores']['frames'] == 2 and result['scores']['scored'] == 0


def test_unlinked_journal_proposals_need_no_video_decode(tmp_path, monkeypatch):
    from wash_dishes import proof_review

    def unexpected_decode(*args, **kwargs):
        pytest.fail("An unlinked track cannot produce any qualifying use photos")

    monkeypatch.setattr(proof_review, "recorded_photos", unexpected_decode)
    judge = proof_review.Judge(tmp_path / "unused-weights", {"threshold": .9, "min_frames": 3})
    data = {"box": BOX, "before_at": 0, "left_at": 38, "late_at": 7240}
    with Journal(tmp_path / "journal.db") as journal:
        for second in range(8, 21):
            journal.record(float(second), [dish(), actor(SECOND_COOK, 1)])
        result = proof_review.judge_proof(judge, data, footage_moments(journal, tmp_path))
    assert result['reason'] == UNLINKED and not result['passed']
    assert result['scores']['unlinked_journal_proposals'] > 0
    assert result['scores']['frames'] == result['scores']['scored'] == 0


def test_worker_resumes_with_earlier_clear_frame_after_primary_failure(store, media):
    now = utcnow()
    logged = now - timedelta(hours=3)
    oid = obligation(store, media, logged, now - timedelta(minutes=1))
    start = int((logged - timedelta(minutes=40)).timestamp())
    record(media.buffer / '1793747900984577979-000000.ts', start + 10, [[], [BOX]])
    record(media.buffer / '1793747900984577979-000001.ts', start + 20, [[BOX]])
    record(media.buffer / '1793747900984577979-000002.ts', start + 30, [[BOX]])
    with Journal(store.root / 'journal.db') as journal:
        for second in range(1, 20):
            detections = [] if second <= 4 else [dish(), actor(FIRST_COOK, 10)] if second <= 6 else [dish()]
            journal.record(start + second, detections)

    checked = []
    def check(oid, arrival, *_):
        from wash_dishes.proof_checks import _image
        before = _image(arrival['before']['jpeg'])
        after = _image(arrival['left']['jpeg'])
        assert (before[74, 65] == after[74, 65]).sum() < 2
        assert arrival['before']['at'] < arrival['putting']['at'] <= arrival['left']['at']
        checked.append(arrival["before"]["at"])
        return {}

    failed = 'the footage has no clear view of the spot before the arrival'
    worker = Proofs(store.root, store, media, check, review=True)
    worker.run_once(lambda *_a, **_kw: failed, now=now)
    row = store.conn.execute('SELECT status,data FROM proofs WHERE obligation_id=?', (oid,)).fetchone()
    assert row['status'] == 'searching' and checked == []
    assert json.loads(row['data'])['cursor'] < logged.timestamp()
    restarted = Proofs(store.root, store, media, check, review=True)
    restarted.run_once(lambda *_a, **_kw: pytest.fail('Primary search was already attempted'), now=now)
    row = store.conn.execute('SELECT status,data FROM proofs WHERE obligation_id=?', (oid,)).fetchone()
    assert row['status'] == 'review' and checked
    assert json.loads(row['data'])['method'] == 'earlier_clear_sighting'
    assert restarted.items() == []


def test_use_after_deposit_needs_a_fresh_photo_after_the_users_full_grace(store, media):
    from datetime import datetime, timezone
    from math import ceil

    from test_proofs import LATE, footage, found, late_dish
    from test_sequences import jpeg

    from wash_dishes.store import parse_stamp, stamp

    proofs = Proofs(store.root, store, media, review=True)
    item = late_dish(store, media)
    oid = item['id']

    def arrival(*args, **kwargs):
        sequence = found(*args, **kwargs)
        sequence['left']['jpeg'] = jpeg((90, 90, 90))
        return sequence

    assert proofs.run_once(arrival) == oid
    late = parse_stamp(item['due_at']) + timedelta(minutes=40)
    # The original deadline has passed. A different cook just used this item again.
    latest_use = late.timestamp() - 15

    def reuse(box, start, end):
        frames = footage(0, 7, 14)(box, start, end)
        for frame, offset in zip(frames, (-14, -7, 0)):
            frame.update(at=latest_use + offset, item_span=[start, end], actor_span=[start, end])
        return frames[:3]

    [result] = review(store.root, store, FakeJudge(using=[.98] * 3), reuse)
    saved = store.conn.execute('SELECT status,data FROM proofs WHERE obligation_id=?', (oid,)).fetchone()
    assert saved['status'] == result['status'] == 'waiting'
    required = latest_use + (parse_stamp(item['due_at']) - parse_stamp(item['created_at'])).total_seconds()
    assert json.loads(saved['data'])['required_late_at'] == required
    assert not (proofs.dir / str(oid) / 'using1.jpg').exists()
    assert proofs.candidate(now=late) is None

    # An intervening snapshot after the old deadline cannot satisfy the retry.
    eligible = datetime.fromtimestamp(ceil(required), timezone.utc)
    media.save_snapshot(oid, jpeg((90, 90, 90)), LATE, at=eligible - timedelta(seconds=1),
                        capture={'stage': 'later', 'box': BOX})
    with store.lock, store.conn:
        store.conn.execute('UPDATE obligations SET last_seen_at=? WHERE id=?', (stamp(eligible), oid))
    observed = {'obligation_id': oid, 'last_seen_at': stamp(eligible), 'role': 'dirty', 'box': BOX}
    assert proofs.candidate(now=eligible) is None
    assert proofs.refresh_waiting(jpeg((90, 90, 90)), [observed], eligible) == 1
    assert proofs.refresh_waiting(jpeg((90, 90, 90)), [observed], eligible) == 0
    assert proofs.run_once(arrival, now=eligible) == oid
    [result] = review(store.root, store, FakeJudge(using=[.98] * 3), reuse)
    assert result['status'] == 'ready'


def test_crowded_record_keeps_short_anchored_cook_visit_and_later_competitor(tmp_path, monkeypatch):
    from wash_dishes.proof_checks import _crop, _image
    from wash_dishes.proof_review import MAX_FRAMES, judge_proof

    encoded = snap(BOX)
    with Journal(tmp_path / 'journal.db') as journal:
        for visit in range(80):
            for second in range(18):
                people = [actor(SECOND_COOK, visit + 1)]
                near = [dish(), *people] if visit == 1 else people
                journal.record(30 * visit + second, near)
        source = footage_moments(journal, tmp_path)
        original = source.proposals(BOX, 0, 2400)
        assert not any(frame['track'] for frame in original)
        data = {'box': BOX, 'before_at': 0, 'left_at': 40, 'late_at': 2400}
        for later_use in (False, True):
            judge = FakeJudge()
            judge.head['min_frames'] = 3

            def read(frames, start, end):
                times = [f['at'] for f in frames]
                assert set(f['at'] for f in original) <= set(times)
                assert len(frames) <= MAX_FRAMES + 12
                judge.scores = [.97 if 31 <= at <= 47 or (later_use and at >= 2350) else .02 for at in times]
                return [f | {'jpeg': encoded} for f in frames]

            monkeypatch.setattr(source, 'read', read)
            result = judge_proof(judge, data, source, reference=[_crop(_image(encoded), BOX)])
            assert result['passed'] is (not later_use)
