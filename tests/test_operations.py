import json
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import jwt
import pytest
from fastapi.testclient import TestClient

from wash_dishes import learning, scheduled
from wash_dishes.app import create_app
from wash_dishes.config import Config
from wash_dishes.installation import MANIFEST, manifest, restore_copy
from wash_dishes.jetson_units import render
from wash_dishes.learning_nightly import nightly
from wash_dishes.store import Store, utcnow


def test_data_base_refuses_old_nested_and_a_different_store(tmp_path, monkeypatch):
    root = tmp_path / 'live'
    Config(root).prepare()
    Store(root).close()
    monkeypatch.setenv('WASHDISHES_DATA_DIR', str(root))
    with pytest.raises(ValueError, match='parent'):
        Config.environment()
    assert not (root / 'live').exists()
    monkeypatch.setenv('WASHDISHES_DATA_DIR', str(tmp_path))
    (tmp_path / 'history.db').touch()
    assert Config.environment().existing_database() == root / 'history.db'
    with pytest.raises(ValueError, match='differs'):
        Config.environment().existing_database(tmp_path / 'wrong.db')


def test_installed_units_keep_one_owner_and_target_only_analysis(tmp_path):
    repo, base = tmp_path / 'checkout', tmp_path / 'data'
    units, enabled = render(repo, base)
    assert {name for name, active in enabled.items() if active} == {'identity', 'learning', 'proof-review'}
    assert 'serve --external-analysis' in units['dish-watch.service']
    assert ' -m wash_dishes analyze' in units[scheduled.ANALYSIS]
    assert ' -m wash_dishes record' in units['dish-watch-recorder.service']
    for name in ('learning', 'proof-review', 'improve'):
        service = units[f'dish-watch-{name}.service']
        assert f'WASHDISHES_DATA_DIR={base}' in service
        assert f'--expect-database "{base}/live/history.db"' in service
        assert 'ExecStopPost=' in service
        assert 'stop dish-watch.service' not in service
    assert '04:45 America/Los_Angeles' in units['dish-watch-learning.timer']
    assert 'Persistent=false' in units['dish-watch-proof-review.timer']
    proof_site = f'Environment="PYTHONPATH={base}/vlm/site"'
    assert proof_site in units['dish-watch-proof-review.service']
    assert all(proof_site not in unit for name, unit in units.items() if name != 'dish-watch-proof-review.service')
    optional, selected = render(repo, base, [(tmp_path / 'truth.json', tmp_path / 'recordings')])
    assert selected['improve'] and not selected['verifier']
    assert f'--truth "{tmp_path}/truth.json"' in optional['dish-watch-improve.service']


def test_hourly_job_can_deliver_handling_when_no_personal_case_is_pending(store, monkeypatch):
    config = Config(store.root)
    motion = store.root.parent / 'vlm' / 'sam2.1-hiera-tiny'
    motion.mkdir(parents=True)
    (motion / 'model.safetensors').touch()
    monkeypatch.setattr(scheduled, 'observation_queue', lambda store: ([], [1]))
    monkeypatch.setattr(scheduled, 'systemctl', lambda *args: pytest.fail('Observation-only work stopped analysis'))
    calls = []
    night = datetime(2026, 12, 11, 3, 5, tzinfo=ZoneInfo(scheduled.TIMEZONE))

    def review(args, *, require_exclusive):
        calls.append(args)
        return [{'dish': 1, 'observations': 2}]

    receipt = scheduled.run_scheduled(config, 'proof-review', expected=config.existing_database(),
                                      command_args=[], execute=review, now=night)
    assert calls == [['review-proofs', '--motion-model-dir', str(motion)]]
    assert receipt['status'] == 'completed'
    assert receipt['proofs']['handling_reports'] == 1 and receipt['proofs']['ready'] == 0

    calls.clear()
    day = night.replace(hour=18)

    def by_day():
        return scheduled.run_scheduled(config, 'proof-review', expected=config.existing_database(),
                                       command_args=[], execute=review, now=day)

    assert by_day()['status'] == 'skipped' and not calls
    monkeypatch.setattr(scheduled, 'proof_pending', lambda _, *, motion: 1)
    monkeypatch.setattr('wash_dishes.proof_review.load_head', lambda _: {})
    assert by_day()['status'] == 'completed'
    assert calls == [['review-proofs', '--motion-model-dir', str(motion), '--held-only']]


def test_proof_maintenance_stops_and_resumes_only_previously_active_analysis(store, monkeypatch):
    actions = []
    state = 'active'

    def control(*args):
        nonlocal state
        actions.append(args)
        if args[0] in ('stop', 'start'):
            state = {'stop': 'inactive', 'start': 'active'}[args[0]]
        return subprocess.CompletedProcess(args, 0, stdout=state)

    monkeypatch.setattr(scheduled, 'systemctl', control)
    monkeypatch.setattr(scheduled, 'proof_pending', lambda _, *, motion: 1)
    monkeypatch.setattr('wash_dishes.proof_review.load_head', lambda _: {})
    config = Config(store.root)

    def read_during_review(args, *, require_exclusive):
        assert args == ['review-proofs']
        assert state == initial
        require_exclusive()
        require_exclusive()
        assert state == 'inactive'
        with scheduled.analysis_lease(config.root) as acquired:
            assert not acquired
        return [{'status': 'ready'}]

    initial = 'active'
    result = scheduled.run_scheduled(config, 'proof-review', expected=config.existing_database(),
                                    command_args=[], execute=read_during_review)
    assert result['status'] == 'completed'
    assert result['proofs'] == {'ready': 1, 'vetoed': 0, 'errors': 0}
    assert [args[0] for args in actions] == ['show', 'stop', 'start']
    assert {args[-1] for args in actions} == {scheduled.ANALYSIS}

    def fail_review(args, *, require_exclusive):
        read_during_review(args, require_exclusive=require_exclusive)
        raise RuntimeError('review failed')

    actions.clear()
    with pytest.raises(RuntimeError, match='review failed'):
        scheduled.run_scheduled(config, 'proof-review', expected=config.existing_database(),
                                command_args=[], execute=fail_review)
    assert state == 'active'
    assert [args[0] for args in actions] == ['show', 'stop', 'start']
    assert json.loads(scheduled.receipt_path(store.root, 'proof-review').read_text())['status'] == 'failed'

    state = initial = 'inactive'
    actions.clear()
    scheduled.run_scheduled(config, 'proof-review', expected=config.existing_database(),
                            command_args=[], execute=read_during_review)
    assert [args[0] for args in actions] == ['show']
    assert state == 'inactive'

    for rows, status, counts in [
        ([{'id': 1, 'status': 'vetoed'}, {'id': 2, 'error': 'invalid model score'}],
         'partial', {'ready': 0, 'vetoed': 1, 'errors': 1}),
        ([{'id': 2, 'error': 'invalid model score'}], 'failed', {'ready': 0, 'vetoed': 0, 'errors': 1}),
    ]:
        receipt = scheduled.run_scheduled(config, 'proof-review', expected=config.existing_database(),
                                          command_args=[], execute=lambda args, **kwargs: rows)
        assert receipt['status'] == status
        assert receipt['proofs'] == counts
        assert receipt['checked'] == counts['ready'] + counts['vetoed']
        assert json.loads(scheduled.receipt_path(store.root, 'proof-review').read_text()) == receipt


@pytest.mark.parametrize("status", ["partial", "failed"])
def test_scheduled_service_signals_unfinished_reviews(tmp_path, monkeypatch, capsys, status):
    from wash_dishes.__main__ import run_command

    config = Config(tmp_path / "live")
    config.prepare()
    Store(config.root).close()
    monkeypatch.setenv('WASHDISHES_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(scheduled, "run_scheduled", lambda *_a, **_kw: {"status": status})
    with pytest.raises(SystemExit) as finished:
        run_command(["scheduled-job", "--expect-database", str(config.existing_database()), "proof-review"])
    assert finished.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"status": status}


def test_resident_answer_reaches_nightly_job_and_operator_receipt(tmp_path, monkeypatch):
    config = Config(tmp_path / 'live', password='operator', workers=False)
    monkeypatch.setenv('SUPABASE_URL', 'https://auth.example')
    monkeypatch.setenv('HOUSE_SITE_ORIGIN', 'https://resident.example')
    monkeypatch.setenv('HOUSE_PUBLIC_ORIGIN', 'https://api.example')
    secret = 'test-key' * 6
    monkeypatch.setenv('SUPABASE_JWT_SECRET', secret)
    monkeypatch.setattr('wash_dishes.learning_nightly.camera_active', lambda: False)
    monkeypatch.setattr('wash_dishes.learning_nightly.os.nice', lambda _: None)
    app = create_app(config)
    web_store = app.state.store
    with web_store.lock, web_store.conn:
        people = [web_store.add_resident(name) for name in ('Ada', 'Bo')]
        for person in people:
            web_store.conn.execute('UPDATE residents SET auth_user_id=? WHERE id=?', (person['name'], person['id']))
        dish = web_store.create_obligation(None, [{'kind': 'pan', 'quantity': 1}])
        web_store.add_evidence(dish['id'], 'picture', 'picture.jpg', 'snapshot', 'Dish left unattended')
        (config.root / 'media/picture.jpg').write_bytes(b'fixture')
        qid = learning.add_question(web_store, source='process-fixture', task='present', evidence_id='picture', obligation_id=dish['id'])
    with TestClient(app) as client:
        for person in people:
            token = jwt.encode({'sub': person['name'], 'iss': 'https://auth.example/auth/v1', 'aud': 'authenticated',
                                'exp': int(utcnow().timestamp()) + 600}, secret, algorithm='HS256')
            headers = {'Authorization': f'Bearer {token}'}
            assert client.get('/house/api/learning', headers=headers).json()['questions'][0]['id'] == qid
            assert client.post(f'/house/api/learning/{qid}/answer', headers=headers, json={'answer': 'yes'}).status_code == 200
        assert client.get('/api/learning').status_code == 401
        other_process_store = Store(config.root)
        now = datetime(2026, 12, 2, 4, 45, tzinfo=ZoneInfo(scheduled.TIMEZONE))
        try:
            result = scheduled.run_scheduled(config, 'learning', expected=config.existing_database(),
                                             command_args=[], execute=lambda _: nightly(other_process_store, now=now), now=now)
        finally:
            other_process_store.close()
        assert client.post('/api/login', json={'password': 'operator'}).status_code == 200
        operator = client.get('/api/learning').json()
        assert operator['runs'][0]['details']['truth_count'] >= 1
        assert operator['runs'][0]['id'] == result['learning_run_id']
        assert next(job['last'] for job in operator['scheduled_jobs'] if job['id'] == 'learning') == result


def test_manifest_validates_assets_and_restores_without_network_settings(tmp_path):
    base = tmp_path / 'backup'
    config = Config(base / 'live')
    config.prepare()
    store = Store(config.root)
    store.set_camera({'host': '127.0.0.1', 'username': 'fixture', 'password': 'fixture', 'stream': 'stream1', 'enabled': True})
    store.add_resident('Ada')
    model = config.root / 'models/dishes-world.pt'
    model.write_bytes(b'synthetic weights')
    store.set_settings({'detector_path': str(model), 'notify_url': 'https://ntfy.sh/private'})
    store.close()
    (config.root / 'house-settings.json').write_text('private auth settings')
    repo = Path(__file__).resolve().parents[1]
    units = tmp_path / 'units'
    units.mkdir()
    for name, content in render(repo, base)[0].items():
        (units / name).write_text(content)
    captured = manifest(config, units=units, frontend_revision='deployment-fixture')
    assert captured.name == MANIFEST
    metadata = json.loads(captured.read_text())
    assert metadata['frontend']['deployed_revision'] == 'deployment-fixture'
    assert metadata['models']['configured_detector'] == metadata['models']['live/models/dishes-world.pt']
    model.write_bytes(b'tampered')
    with pytest.raises(ValueError, match='models'):
        restore_copy(base, tmp_path / 'broken')
    assert not (tmp_path / 'broken').exists()

    model.write_bytes(b'synthetic weights')
    restored = restore_copy(base, tmp_path / 'restored')
    readback = Store(restored)
    try:
        settings = readback.settings(private=True)
        assert not settings['camera_enabled'] and 'camera' not in settings and not settings['notify_url']
        assert settings['detector_path'] == str(restored / 'models/dishes-world.pt')
        assert readback.residents()[0]['name'] == 'Ada'
        assert not (restored / 'house-settings.json').exists()
    finally:
        readback.close()


def test_manifest_for_copied_release_hashes_installed_files(tmp_path):
    from wash_dishes.installation import RELEASE_INVENTORY, digest
    source = tmp_path / 'application'
    source.mkdir()
    (source / 'house-site').mkdir()
    web = source / 'house-site/index.html'
    web.write_text('resident app')
    (source / 'pyproject.toml').write_text('[project]')
    (source / RELEASE_INVENTORY).write_text(json.dumps({
        'revision': 'tree:fixture', 'files': ['house-site/index.html', 'pyproject.toml']}))
    base = tmp_path / 'data'
    config = Config(base / 'live')
    config.prepare()
    Store(config.root).close()
    units = tmp_path / 'units'
    units.mkdir()
    for name, content in render(source, base)[0].items():
        (units / name).write_text(content)
    models = base / 'vlm/sam2.1-hiera-tiny'
    models.mkdir(parents=True)
    (models / 'model.safetensors').write_bytes(b'fixture')
    receipt = json.loads(manifest(config, repo=source, units=units, frontend_revision='test').read_text())
    assert receipt['application']['revision'] == 'tree:fixture'
    assert receipt['frontend']['assets']['house-site/index.html'] == digest(web)
    assert receipt['models']['vlm/sam2.1-hiera-tiny/model.safetensors'] == digest(models / 'model.safetensors')
    assert (restore_copy(base, tmp_path / 'copy', repo=source).parent / 'vlm/sam2.1-hiera-tiny/model.safetensors').is_file()
    web.unlink()
    with pytest.raises(ValueError, match='missing a file'):
        manifest(config, repo=source, units=units, frontend_revision='test')
