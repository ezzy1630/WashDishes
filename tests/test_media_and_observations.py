import os
import shutil
import subprocess
import threading
import time
from datetime import timedelta

import pytest

from wash_dishes.camera import Camera
from wash_dishes.config import Config
from wash_dishes.demo import evidence
from wash_dishes.runtime import Runtime
from wash_dishes.store import utcnow
from wash_dishes.vision import IdentityConsensus, LocalVision


def make_item(store, minutes=0, owner=None):
    return store.create_obligation(owner, [{"kind": "plate", "quantity": 1}], at=utcnow() - timedelta(minutes=minutes))


def test_retention_expires_media_but_preserves_ledger(store, media):
    item = make_item(store)
    evidence(store, media, item)
    e = store.all_evidence()[0]
    with store.lock, store.conn:
        store.conn.execute("UPDATE evidence SET expires_at=? WHERE id=?", ((utcnow() - timedelta(days=1)).isoformat(), e["id"]))
    media.cleanup()
    assert not media.safe_path(e["filename"]).exists()
    saved = store.obligation(item["id"])
    assert saved["status"] == "review"
    assert saved["evidence"][0]["expired"]
    assert saved["evidence"][0]["url"] is None


def test_confirmed_overdue_evidence_is_promoted(store, media):
    owner = store.add_resident("A")["id"]
    item = make_item(store, minutes=100, owner=owner)
    # Save ordinary evidence before the overdue observation.
    from wash_dishes.store import stamp
    path = media.safe_path("example.jpg")
    path.write_bytes(b"image")
    store.add_evidence(item["id"], "example", path.name, "snapshot", "Deposit", expires=utcnow() + timedelta(days=7))
    store.record_seen(item["id"])
    assert store.evidence("example")["expires_at"] >= stamp(utcnow() + timedelta(days=29))


def test_quota_reclaims_raw_before_evidence_and_never_follows_symlink(store, media, tmp_path):
    store.set_settings({"storage_limit_gb": 0.1})
    outside = tmp_path / "outside.ts"
    outside.write_bytes(b"keep me")
    (media.buffer / "link.ts").symlink_to(outside)
    for index in range(2):
        path = media.buffer / f"record-{index}.ts"
        with path.open("wb") as output:
            output.truncate(70_000_000)
        old = time.time() - 100 - index
        os.utime(path, (old, old))
    item = make_item(store)
    evidence(store, media, item)
    status = media.cleanup()
    assert status["used_bytes"] <= status["limit_bytes"]
    assert status["removed_files"] >= 1
    assert not store.all_evidence()[0]["expired"]
    assert outside.read_bytes() == b"keep me"
    with pytest.raises(ValueError):
        media.safe_path("../outside.ts")


def test_stale_snapshot_and_pause_do_not_claim_connected(store, media):
    camera = Camera(store.root, store, media)
    camera.frame = b"\xff\xd8fake\xff\xd9"
    camera.frame_time = (utcnow() - timedelta(seconds=30)).isoformat()
    assert camera.snapshot() is None
    assert not camera.status()["connected"]


def test_frame_mailbox_remains_available_while_model_lock_is_held(store, media):
    runtime = Runtime(Config(store.root, workers=False), store, media)
    delivered = threading.Event()

    def deliver():
        runtime.offer_frame(b"jpeg", "one")
        delivered.set()

    with runtime.lock:
        producer = threading.Thread(target=deliver)
        producer.start()
        accepted = delivered.wait(1)
    producer.join(timeout=2)
    assert accepted, "Inference must not block the camera's frame producer."
    assert runtime.pending[:2] == (b"jpeg", "one")


def test_a_frame_is_journaled_with_the_closer_area_looks_made_for_it(store, media):
    # The full-room pass misses small sink dishes; only the area look saw this cup.
    runtime = Runtime(Config(store.root, workers=False), store, media)
    sink = {"id": "sink", "role": "sink", "box": [.5, .5, .4, .4]}
    person = {"kind": "person", "score": .9, "box": [.1, .1, .2, .6]}
    # The room pass is kept as it was, including two names for one pot.
    pot, bowl = {"kind": "pot", "score": .4, "box": [.7, .7, .1, .1]}, {"kind": "bowl", "score": .3, "box": [.7, .7, .1, .1]}
    cup = {"kind": "cup", "score": .5, "box": [.6, .6, .05, .05]}
    stray = {"kind": "bowl", "score": .6, "box": [.1, .8, .05, .05], "detail_area": "sink"}  # outside its area
    at = utcnow()
    runtime._remember_frame(at, [person, pot, bowl], [cup, dict(cup), stray, dict(pot)], [sink])
    runtime.journal.flush()
    [frame] = runtime.journal.frames(at.timestamp() - 1, at.timestamp() + 1)
    assert sorted(d["kind"] for d in frame["detections"]) == ["bowl", "cup", "person", "pot"]


@pytest.mark.parametrize("change", ["pause", "reconnect"])
def test_inflight_observation_is_discarded_when_camera_changes(store, media, monkeypatch, change):
    runtime = Runtime(Config(store.root, workers=False), store, media)
    store.set_settings({"camera_enabled": True, "vision_enabled": True})
    started, release = threading.Event(), threading.Event()
    saved = []

    class SlowEngine:
        def reset_observations(self):
            pass

        def status(self):
            return {"ready": True, "message": "Ready"}

        def occupancy(self, areas, people):
            return {}

        def analyze(self, jpeg, **kwargs):
            started.set()
            assert release.wait(3)
            return {"detections": [{"kind": "plate"}]}

    monkeypatch.setattr(runtime, "local_vision", lambda: SlowEngine())
    monkeypatch.setattr(runtime.inventory, "process", lambda *args, **kwargs: saved.append(args))
    runtime.offer_frame(b"jpeg", runtime.camera.stream_generation)
    worker = threading.Thread(target=runtime._run)
    worker.start()
    try:
        assert started.wait(3)
        if change == "pause":
            store.set_settings({"camera_enabled": False})
        runtime.camera.restart()
    finally:
        runtime.stop_event.set()
        release.set()
        worker.join(timeout=3)
    assert not worker.is_alive()
    assert saved == []


def test_reconnect_requires_three_fresh_identity_matches_after_discarded_inference(store, media, monkeypatch):
    runtime = Runtime(Config(store.root, workers=False), store, media)
    store.set_settings({"camera_enabled": True, "vision_enabled": True})
    started, release = threading.Event(), threading.Event()
    accepted = threading.Condition()
    identities = []

    class Engine(LocalVision):
        def __init__(self):
            super().__init__(store.root)
            self.calls = 0
            self._consensus = IdentityConsensus()

        def status(self):
            return {"ready": True, "message": "Ready"}

        def occupancy(self, areas, people):
            return {}

        def analyze(self, jpeg, **kwargs):
            self.calls += 1
            if self.calls == 3:
                started.set()
                assert release.wait(3)
            return {"detections": [], "resident_id": self._consensus.observe(1, eligible=True)}

    engine = Engine()
    runtime.vision = engine
    monkeypatch.setattr(runtime, "local_vision", lambda: engine)

    def record(analysis, *args, **kwargs):
        with accepted:
            identities.append(analysis["resident_id"])
            accepted.notify_all()

    def feed_and_wait(count):
        runtime.offer_frame(b"jpeg", runtime.camera.stream_generation)
        with accepted:
            assert accepted.wait_for(lambda: len(identities) == count, timeout=3)

    monkeypatch.setattr(runtime.inventory, "process", record)
    worker = threading.Thread(target=runtime._run)
    worker.start()
    try:
        feed_and_wait(1)
        feed_and_wait(2)
        runtime.offer_frame(b"jpeg", runtime.camera.stream_generation)
        assert started.wait(3)
        runtime.camera.restart()
        runtime.offer_frame(b"jpeg", runtime.camera.stream_generation)
        release.set()
        with accepted:
            assert accepted.wait_for(lambda: len(identities) == 3, timeout=3)
        feed_and_wait(4)
        feed_and_wait(5)
        assert identities == [None, None, None, None, 1]
    finally:
        runtime.stop_event.set()
        release.set()
        worker.join(timeout=3)
    assert not worker.is_alive()


def test_every_look_in_a_second_reaches_the_detector_log(store, media, monkeypatch):
    """Frame times cut to the whole second once left one look a second of the four the camera gave."""
    import io
    from types import SimpleNamespace

    from wash_dishes import camera as camera_module
    from wash_dishes.store import parse_stamp

    start = utcnow().replace(microsecond=0)
    times = [start + timedelta(milliseconds=ms) for ms in (40, 310, 520, 790)]
    clock = iter(times)
    runtime = Runtime(Config(store.root, workers=False), store, media)
    store.set_settings({"camera_enabled": True, "vision_enabled": True})
    frames = []
    feed = runtime.camera
    feed.callback = lambda *frame: frames.append(frame)
    feed.process = SimpleNamespace(stdout=io.BytesIO(b"\xff\xd8frame\xff\xd9" * 4), poll=lambda: None)
    with monkeypatch.context() as patch:
        patch.setattr(camera_module, "utcnow", lambda: next(clock))
        feed._read_frames(feed.process, feed.stream_generation)
    assert [parse_stamp(at) for _, _, at in frames] == times

    class Engine:
        last_image = None

        def reset_observations(self):
            pass

        def status(self):
            return {"ready": True, "message": "Ready"}

        def occupancy(self, areas, people):
            return {}

        def analyze(self, jpeg):
            return {"detections": []}

    monkeypatch.setattr(runtime, "local_vision", lambda: engine)
    engine = Engine()
    recorded = []
    monkeypatch.setattr(runtime.inventory, "process", lambda *args, **kwargs: recorded.append(args[5]))
    worker = threading.Thread(target=runtime._run)
    worker.start()
    try:
        for count, frame in enumerate(frames, 1):
            runtime.offer_frame(*frame)
            deadline = time.monotonic() + 3
            while (runtime.journal.last_at or 0) < times[count - 1].timestamp() and time.monotonic() < deadline:
                time.sleep(.01)
    finally:
        runtime.stop_event.set()
        worker.join(timeout=3)
    assert [f["at"] for f in runtime.journal.frames(0, times[-1].timestamp())] == [at.timestamp() for at in times]
    assert not any(at.microsecond for at in recorded)  # Saved records keep whole seconds.


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg integration requires the local binary")
def test_real_ffmpeg_segment_export_is_playable(store, media):
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10", "-t", "4", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "10", "-f", "segment", "-segment_time", "1", "-reset_timestamps", "1", "-y", str(media.buffer / "fixture-%03d.ts")]
    subprocess.run(command, check=True, timeout=15)
    item = make_item(store)
    evidence_id = media.save_recent_clip(item["id"], seconds=30)
    assert evidence_id
    file = media.safe_path(store.evidence(evidence_id)["filename"])
    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "default=nw=1", str(file)], capture_output=True, text=True, check=True, timeout=5)
    assert "codec_name=h264" in result.stdout


def test_deadline_scan_work_stays_bounded_with_unrelated_movement_history(store):
    now = utcnow()
    current = [make_item(store) for _ in range(25)]
    history = make_item(store, minutes=240)
    with store.lock, store.conn:
        store.conn.execute("UPDATE obligations SET lifecycle='cleared' WHERE id=?", (history['id'],))
        store.conn.executemany('INSERT INTO events(obligation_id,created_at,event,description,data) VALUES(?,?,?,?,?)',
                               [(history['id'], (now-timedelta(hours=2)).isoformat(), 'dish_picked_up', 'Historical pickup', '{}')] * 1000)
    before = store.conn.execute('SELECT count(*) FROM events').fetchone()[0]
    steps = 0

    def budget():
        nonlocal steps
        steps += 1
        # Count SQLite work rather than wall time: slow/shared Jetsons must not
        # flake, and unrelated history must not be rescanned for every dish.
        return int(steps >= 1200)

    store.conn.set_progress_handler(budget, 1000)
    try:
        assert store.scan_deadlines(now) == 0
    finally:
        store.conn.set_progress_handler(None, 0)
    assert store.conn.execute("SELECT count(*) FROM obligations WHERE lifecycle='open'").fetchone()[0] == len(current)
    assert store.conn.execute('SELECT count(*) FROM events').fetchone()[0] == before


def test_before_deadline_removal_preserves_movement_reopen_and_timer_boundaries(store):
    now = utcnow()

    def event(kind, oid=None, *, at):
        with store.lock, store.conn:
            store._event(oid, kind, 'Synthetic movement history', at=at)

    records = {key: make_item(store, minutes=180) for key in (
        'eligible', 'recent', 'moved_back', 'reopened', 'unknown_timer', 'archived', 'resolved', 'at_deadline', 'no_pickup')}
    for key, item in records.items():
        if key != 'no_pickup':
            at = now - timedelta(minutes=120)
            if key == 'recent':
                at = now - timedelta(minutes=20)
            elif key == 'at_deadline':
                at = now - timedelta(minutes=90)  # fixture's 90-minute deadline
            event('dish_picked_up', item['id'], at=at)
    event('dish_moved', records['moved_back']['id'], at=now-timedelta(minutes=110))
    event('reopen', records['reopened']['id'], at=now-timedelta(minutes=110))
    # A global event with a NULL obligation must not act as another dish's pickup.
    event('dish_picked_up', at=now-timedelta(minutes=120))
    with store.lock, store.conn:
        store.conn.execute('UPDATE obligations SET timing_known=0 WHERE id=?', (records['unknown_timer']['id'],))
        store.conn.execute('UPDATE obligations SET archived_at=? WHERE id=?', (now.isoformat(), records['archived']['id']))
        store.conn.execute("UPDATE obligations SET lifecycle='resolved',resolved_at=? WHERE id=?",
                           (now.isoformat(), records['resolved']['id']))
    store.scan_deadlines(now)
    cleared = {r[0] for r in store.conn.execute("SELECT id FROM obligations WHERE lifecycle='cleared'")}
    assert cleared == {records['eligible']['id']}
    saved = store.obligation(records['eligible']['id'])
    assert saved['cleaner_id'] is None
    assert not saved['overdue_verified']
    assert 'Where it went was not observed' in saved['reason']
