"""Private analysis process controls shared by the operator API and analysis service."""
from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import socket
import threading
from contextlib import contextmanager, suppress
from socketserver import StreamRequestHandler, ThreadingUnixStreamServer

from .camera import Camera
from .config import validate_settings
from .media import Media
from .runtime import Runtime
from .store import Store
from .vision import LocalVision, VisionError

SOCKET = '.analysis.sock'
COMMAND_BYTES = 64 * 1024
RESPONSE_BYTES = 9 * 1024 * 1024
log = logging.getLogger(__name__)


class AnalysisUnavailable(RuntimeError):
    pass


@contextmanager
def analysis_lease(root, name='.analysis.lock'):
    """Hold the hardware lease until the worker or maintenance process exits."""
    with (root / name).open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            try:
                yield True
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def publish_view(runtime):
    with runtime.lock:
        confirmed = runtime.confirm_view()
        if confirmed:
            runtime.reset_observations()
        return runtime.alignment.status() if confirmed else None


def update_areas(runtime, patch):
    validate_settings(patch)
    with runtime.lock:
        if not publish_view(runtime):
            raise ValueError("Connect the camera before changing the monitored areas.")
        return runtime.store.set_settings(patch)


class AnalysisServer(ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, runtime):
        self.runtime = runtime
        super().__init__(str(path), AnalysisRequest)
        path.chmod(0o600)


class AnalysisRequest(StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        runtime = self.server.runtime
        try:
            op, args = json.loads(self.rfile.readline(COMMAND_BYTES))
            handlers = {
                'live': runtime.live_state,
                'frame': runtime.live_frame,
                'capture': runtime.capture_frame,
                'confirm_view': lambda: publish_view(runtime),
                'areas': lambda patch: update_areas(runtime, patch),
                'reset': runtime.reset_observations,
            }
            result = handlers[op](*args)
            reply = b'J' + json.dumps(result).encode() if not isinstance(result, bytes) else b'B' + result
        except (ValueError, LookupError, VisionError) as error:
            reply = b'E' + str(error).encode()
        except Exception:
            log.exception('Analysis operator request failed')
            reply = b'F'
        with suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(reply)


class SplitRuntime(Runtime):
    """Only the preview decoder stays in the API process. Analysis owns detector state."""
    def __init__(self, config, store, media):
        super().__init__(config, store, media)
        self.camera = Camera(config.root, store, media, role='preview')
        self.operator_vision = LocalVision(config.root)

    def _request(self, op, *args):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(5 if op in ('live', 'frame') else 20)
                client.connect(str(self.config.root / SOCKET))
                client.sendall(json.dumps([op, args]).encode() + b'\n')
                with client.makefile('rb') as response:
                    message = response.read(RESPONSE_BYTES)
        except OSError as error:
            raise AnalysisUnavailable('Analysis is unavailable. Try again after it resumes.') from error
        kind, payload = message[:1], message[1:]
        if kind == b'E':
            raise ValueError(payload.decode())
        if kind == b'J':
            return json.loads(payload)
        if kind == b'B':
            return payload
        raise AnalysisUnavailable('Analysis could not complete the request. Try again after it resumes.')

    def analysis_live(self):
        try:
            return self._request('live')
        except AnalysisUnavailable:
            return None

    def start(self):
        if not self.config.demo:
            self.camera.start()
            self.notify_thread = threading.Thread(target=self._notify_worker, name='notify-worker', daemon=True)
            self.notify_thread.start()

    def areas(self, settings):
        state = self.analysis_live()
        return state['areas'] if state is not None else super().areas(settings)

    def live_state(self):
        state = self.analysis_live()
        camera = self.camera.status()
        if state is not None:
            return state | {'camera': camera | {k: state['camera'][k] for k in ('vision_status', 'view')}
                            | {'analysis_running': True}}
        return {'fresh': False, 'live': None, 'history': [], 'areas': [
            area | {'reference': self.operator_vision.has_reference(area['id'])}
            for area in super().areas(self.store.settings())], 'vision_enabled': self.store.settings()['vision_enabled'],
            'camera': camera | {'analysis_running': False, 'view': {'state': 'unknown'},
                                'vision_status': 'Analysis is paused or unavailable. Recording is independent.'}}

    def camera_status(self):
        return self.live_state()['camera']

    def live_frame(self, frame_id):
        try:
            return self._request('frame', frame_id)
        except AnalysisUnavailable:
            return None

    def capture_frame(self, frame_id, purpose):
        return self._request('capture', frame_id, purpose)

    def local_vision(self):
        return self.operator_vision

    def confirm_view(self, jpeg=None):
        return self._request('confirm_view')

    def update_areas(self, patch):
        return self._request('areas', patch)

    def reset_observations(self):
        try:
            self._request('reset')
        except AnalysisUnavailable:
            pass  # A new analysis process starts with fresh observations.


def run_analysis(config):
    os.environ['WASHDISHES_RECORDER'] = 'external'
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    path = config.root / SOCKET
    with analysis_lease(config.root) as acquired:
        if not acquired:
            raise AnalysisUnavailable('Another analysis or maintenance process owns the camera models.')
        path.unlink(missing_ok=True)
        store = Store(config.root)
        runtime = Runtime(config, store, Media(config.root, store))
        try:
            with AnalysisServer(path, runtime) as server:
                listener = threading.Thread(target=server.serve_forever, daemon=True)
                runtime.start(notify=False)
                listener.start()
                print(f'Analysis ready for {config.root}', flush=True)
                try:
                    stop.wait()
                finally:
                    server.shutdown()
                    listener.join()
        finally:
            runtime.stop()
            store.close()
            path.unlink(missing_ok=True)
