"""Atomic JSON replacement and per-path, reentrant thread/process transactions."""
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path


_locks = {}
_guard = threading.Lock()
_held = threading.local()


@contextmanager
def path_lock(path):
    key = os.path.normcase(str(Path(path).resolve()))
    with _guard:
        lock = _locks.setdefault(key, threading.RLock())
    with lock:
        held = getattr(_held, "paths", {})
        if key in held:
            yield
            return
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(key + ".lock", "a+b") as stream:
            # Lock a stable sidecar: replacing the JSON must not replace the lock.
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            held[key] = True
            _held.paths = held
            try:
                yield
            finally:
                del held[key]
                stream.seek(0)
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def store_access(method):
    """Reload inside the transaction so separate store instances cannot lose updates."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with path_lock(self.file_path):
            self._load()
            return method(self, *args, **kwargs)
    return wrapped


def atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(6):
            try:
                os.replace(name, path)
                break
            except PermissionError as exc:
                # Windows indexers/antivirus can briefly hold a closed file open.
                if os.name != "nt" or getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == 5:
                    raise
                time.sleep(.01 * 2 ** attempt)
    finally:
        if os.path.exists(name):
            os.unlink(name)
