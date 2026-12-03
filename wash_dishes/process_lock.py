"""Keep existing critical sections intact when workers share a private data root."""
from __future__ import annotations

import fcntl
import threading
import time
from weakref import WeakValueDictionary

_locks = WeakValueDictionary()
_registry = threading.Lock()


class ProcessLock:
    def __init__(self, path):
        self.path = path
        self.thread = threading.RLock()
        self.owner = None
        self.depth = 0
        self.handle = None

    def acquire(self, blocking=True, timeout=-1):
        deadline = time.monotonic() + timeout if timeout >= 0 else None
        if not self.thread.acquire(blocking, timeout):
            return False
        try:
            if not self.depth:
                handle = self.path.open('a')
                try:
                    if blocking and deadline is None:
                        fcntl.flock(handle, fcntl.LOCK_EX)
                    else:
                        while True:
                            try:
                                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                break
                            except BlockingIOError:
                                if not blocking or time.monotonic() >= deadline:
                                    handle.close()
                                    self.thread.release()
                                    return False
                                time.sleep(min(.01, max(0, deadline - time.monotonic())))
                except BaseException:
                    handle.close()
                    raise
                self.handle = handle
                self.owner = threading.get_ident()
            self.depth += 1
            return True
        except BaseException:
            self.thread.release()
            raise

    def release(self):
        if self.owner != threading.get_ident():
            raise RuntimeError('Cannot release a lock owned by another thread.')
        self.depth -= 1
        try:
            if not self.depth:
                self.handle.close()
                self.handle = None
                self.owner = None
        finally:
            self.thread.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()


def process_lock(root, name):
    folder = root.resolve() / '.locks'
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / name
    with _registry:
        lock = _locks.get(path)
        if lock is None:
            lock = _locks[path] = ProcessLock(path)
        return lock
