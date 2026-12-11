"""Work that repeats every few seconds must not get slower as old dishes pile up.

It has, five times (d185faf, 88859e3, 2d549c7, 0871541, 60dab4d): a query read all of history while
holding the lock the camera and the house page wait on. If this fails, reach the history table by
obligation_id, by id>?, or by created_at>?, and leave expired rows out of the query.
"""
from datetime import timedelta

import pytest

from wash_dishes import house_cleanup
from wash_dishes.proofs import Proofs
from wash_dishes.sequences import SequenceCollection
from wash_dishes.store import stamp, utcnow

OLD_DISHES = 500
STEPS_PER_OLD_DISH = 30  # a few index entries each; reading rows or searching per dish is far more

JOBS = {
    "deadline scan": lambda store, media: store.scan_deadlines,
    "footage and photo cleanup": lambda store, media: media.cleanup,
    "late-dish alerts": lambda store, media: lambda: store.events_after(store.latest_event_id(), ("deadline_passed",)),
    "evidence collages": lambda store, media: SequenceCollection(store, media).refresh,
    "next proof": lambda store, media: Proofs(store.root, store, media).candidate,
    "proof cards": lambda store, media: Proofs(store.root, store, media).items,
    "still-out cards": lambda store, media: Proofs(store.root, store, media).out_items,
    "house cleanup list": lambda store, media: lambda: house_cleanup.items(store, utcnow()),
}


def pile_up_old_dishes(store, count):
    """Closed dishes from a month ago, with the events and expired photos they leave behind."""
    old = stamp(utcnow() - timedelta(days=30))
    first = store.create_obligation(None, [{"kind": "cup", "quantity": 1}], candidate=True, source="vision",
                                    at=utcnow() - timedelta(days=30), box=[.1, .1, .1, .1], location="Counter")["id"]
    conn = store.conn
    with conn:
        conn.execute("UPDATE obligations SET lifecycle='resolved',resolved_at=? WHERE id=?", (old, first))
        columns = [row[1] for row in conn.execute("PRAGMA table_info(obligations)") if row[1] not in ("id", "track_key")]
        conn.executemany(f"INSERT INTO obligations({','.join(columns)}) SELECT {','.join(columns)} FROM obligations WHERE id=?",
                         [(first,)] * count)
        ids = [row[0] for row in conn.execute("SELECT id FROM obligations WHERE id>?", (first,))]
        conn.executemany("INSERT INTO events(obligation_id,created_at,event,description) VALUES(?,?,?,'')",
                         [(i, old, event) for i in ids for event in ("dish_picked_up", "dish_moved", "deadline_passed", "identity_prediction")])
        conn.executemany("INSERT INTO evidence(id,obligation_id,kind,label,filename,created_at,expires_at,expired) VALUES(?,?,'snapshot',?,?,?,?,1)",
                         [(f"{i}-{n}", i, label, f"{i}-{n}.jpg", old, old) for i in ids
                          for n, label in enumerate(("Before it was put down", "Dish left unattended"))])


def cost(store, run):
    ticks = []
    written = store.conn.total_changes
    store.conn.set_progress_handler(lambda: ticks.append(1) and None, 10)
    try:
        run()
    finally:
        store.conn.set_progress_handler(None, 0)
    return len(ticks) * 10, store.conn.total_changes - written


@pytest.mark.parametrize("name", JOBS)
def test_old_dishes_do_not_slow_down_a_job_that_repeats(store, media, name):
    for _ in range(10):  # still out, so every job has something to look at
        store.create_obligation(None, [{"kind": "cup", "quantity": 1}], candidate=True, source="vision",
                                box=[.1, .1, .1, .1], location="Counter")
    run = JOBS[name](store, media)
    run()
    before, _ = cost(store, run)
    pile_up_old_dishes(store, OLD_DISHES)
    run()
    after, rewritten = cost(store, run)
    assert rewritten == 0, f"{name} rewrites {rewritten} rows every time it runs, with nothing to do"
    each = (after - before) / OLD_DISHES
    assert each <= STEPS_PER_OLD_DISH, f"{name} does {each:.0f} database steps for every closed dish the house ever had"
