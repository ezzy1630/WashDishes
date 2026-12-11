from datetime import timedelta
from pathlib import Path

from test_inventory import AREAS

from wash_dishes.proof_transfer import follow, forward_pictures
from wash_dishes.store import parse_stamp


def move(at, x):
    return at, [x, .56, .06, .08], f'original at {at}'.encode(), '123-005.ts'


def test_track_ends_at_first_gap_and_keeps_actual_last_sink_capture():
    positions = [.16, .20, .24, .28, .32, .35]
    samples = [move(10 + i / 4, x) for i, x in enumerate(positions)]
    result, picture = follow([*samples, move(15, .55)], samples[0][1], AREAS, 'counter')
    assert result['status'] == 'last_seen_at_sink'
    assert result['last_seen']['at'] == samples[-1][0]
    assert len(result['frames']) == len(samples)
    assert picture == samples[-1][2]


def test_transient_sink_crossing_and_reacquired_neighbor_do_not_verify_a_sink_move():
    near = [move(i/4, x) for i, x in enumerate([.16, .20, .24, .28, .32, .36, .42, .48, .54])]
    assert follow(near, near[0][1], AREAS, 'counter')[0]['status'] == 'unresolved'
    jumped = [move(10, .05), move(10.25, .07), move(10.5, .35), move(10.75, .36)]
    result, picture = follow(jumped, jumped[0][1], AREAS, 'counter')
    assert len(result['frames']) == 2 and picture is None


def test_decode_stops_on_recorder_restart_even_when_file_clocks_touch(tmp_path, monkeypatch):
    import time
    segments = [(20, 20.5, tmp_path/'123-001.ts'), (20.5, 21, tmp_path/'124-002.ts')]
    monkeypatch.setattr('wash_dishes.proof_transfer.decoded_photos',
                        lambda segment, **opts: [(segment[0], b'frame')])
    assert [r[0] for r in forward_pictures(segments, 20, time.monotonic()+2)] == [20]


def test_first_observed_absence_after_deadline_is_not_an_on_time_pickup(store):
    from wash_dishes.store import utcnow
    item = store.create_obligation(None, [{'kind': 'pan', 'quantity': 1}], candidate=True,
                                   source='vision', timing_known=True, at=utcnow()-timedelta(hours=3))
    due = parse_stamp(item['due_at'])
    last = due - timedelta(minutes=3)
    store.record_seen(item['id'], last)
    store.note_gone(item['id'], 'Counter', first_missing=due+timedelta(minutes=2),
                    checked_at=due+timedelta(minutes=12), box=[.1, .56, .05, .06],
                    area_id='counter', areas=AREAS)
    store.scan_deadlines(now=due+timedelta(hours=1))
    saved = store.obligation(item['id'])
    assert saved['lifecycle'] == 'resolved' and saved['closure_kind'] == 'missing'
    assert saved['left_out_at'] is None and saved['cleaner_id'] is None
    window = next(e['data'] for e in saved['events'] if e['event']=='dish_picked_up')
    assert parse_stamp(window['last_seen_at']) == last
    assert parse_stamp(window['first_missing_at']) == due+timedelta(minutes=2)
    assert window['areas'] == AREAS


def test_departure_review_searches_original_absence_window_and_stops_at_later_visitor(tmp_path, monkeypatch):
    import time

    import numpy as np

    from wash_dishes.proof_transfer import departure_window
    from wash_dishes.putdown import Sample

    def sample(segment, box, *, deadline):
        begin, end, _ = segment
        assert begin < 25  # A later visitor is inside the confirmation grace period.
        return [Sample(at, np.full((4, 4), float(at >= 14))) for at in range(begin, end, 2)]

    source = [(10*i, 10*i+10, tmp_path/f'1-{i}.ts') for i in range(65)]
    monkeypatch.setattr('wash_dishes.proof_transfer.samples', sample)
    assert departure_window(source, [.12, .2, .1, .1], 10, 18, 618, time.monotonic()+2) == (10, 12, 14)


def test_a_slow_dish_is_left_unresolved_and_the_next_dish_is_still_reviewed(store, monkeypatch):
    import json

    from wash_dishes import proof_transfer
    from wash_dishes.store import utcnow
    start = (utcnow() - timedelta(hours=1)).replace(microsecond=0)
    for i in range(2):
        item = store.create_obligation(None, [{'kind': 'pan', 'quantity': 1}], candidate=True,
                                       source='vision', timing_known=True, at=start)
        last = start + timedelta(minutes=5 + 10*i)
        store.record_seen(item['id'], last)
        store.note_gone(item['id'], 'Counter', first_missing=last+timedelta(seconds=8),
                        checked_at=last+timedelta(minutes=2), box=[.1, .56, .05, .06],
                        area_id='counter', areas=AREAS)
    begin = start.timestamp()
    segments = [(begin + 10*i, begin + 10*i + 10, store.root/'buffer'/f'1-{i:06}.ts') for i in range(300)]
    monkeypatch.setattr(proof_transfer, 'retained_segments', lambda _: segments)
    searched = []

    def window(_, box, last, *rest):
        searched.append(last)
        if len(searched) == 1:
            raise TimeoutError('Departure search timed out')

    monkeypatch.setattr(proof_transfer, 'departure_window', window)
    result = proof_transfer.review_transfers(store, store.root/'model', 'cpu')
    assert [row['status'] for row in result] == ['unresolved', 'unresolved'] and len(searched) == 2
    first = json.loads((Path(result[0]['packet'])/'review.json').read_text())
    assert first['reason'] == 'Departure search timed out'
    # The slow dish is settled: it must not pause the camera again every hour.
    assert proof_transfer.pending_transfers(store, segments) == []
