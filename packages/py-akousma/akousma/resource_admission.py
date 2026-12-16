"""One heavy managed operation per host. OS locks survive no process death.

This bounds active compute, not persistent model residency or physical RAM.
Never hold this lease across an HTTP request to another lease-owning service.
"""

from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
import fcntl
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time

_local = threading.local()


def resource_directory():
    return Path(
        os.environ.get(
            "LISTENINGSTACK_RESOURCE_DIR",
            str(Path.home() / ".local/share/listening-stack/resources"),
        )
    )


def _open_lock():
    directory = resource_directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / "heavy.lock", os.O_RDWR | os.O_CREAT, 0o600)
    return os.fdopen(fd, "r+")


def _holder_path():
    return resource_directory() / "heavy.holder.json"


def _write_holder(payload: dict) -> None:
    path = _holder_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".heavy-holder-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _clear_holder() -> None:
    try:
        _holder_path().unlink(missing_ok=True)
    except OSError:
        pass


@contextmanager
def heavy_lease(owner, capability, *, timeout=900, checkpoint=None):
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("lease timeout must be positive")
    identity = (os.getpid(), str(resource_directory().resolve()))
    if getattr(_local, "identity", None) == identity:
        if checkpoint:
            checkpoint()
        yield
        return
    waiting = time.monotonic()
    deadline = waiting + timeout
    with _open_lock() as stream:
        while True:
            if checkpoint:
                checkpoint()
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("heavy worker admission timed out")
                time.sleep(0.05)
        # How long this thread waited for another holder: a generation that waited
        # behind a listening is otherwise indistinguishable from a slow generation.
        _local.last_wait_seconds = time.monotonic() - waiting
        try:
            if checkpoint:
                checkpoint()
            _write_holder(
                {
                    "owner": owner,
                    "capability": capability,
                    "pid": os.getpid(),
                    "started_at": time.time(),
                }
            )
            _local.identity = identity
            yield
        finally:
            _local.identity = None
            _clear_holder()
            fcntl.flock(stream, fcntl.LOCK_UN)


def last_wait_seconds():
    """Seconds this thread last waited to acquire the lease, or None if it never did."""
    return getattr(_local, "last_wait_seconds", None)


def admission_status():
    from .residency import resident_status
    resident = resident_status()
    idle = dict(residency=resident, capacity=1, busy=False, holder=None,
                scope="managed heavy operations")
    try:
        stream = (resource_directory() / "heavy.lock").open("rb")
    except FileNotFoundError:
        return idle
    with stream:
        try:
            # Shared probes coexist and never create a lease or its parent directory.
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = None
            try:
                holder = json.loads(_holder_path().read_text(encoding="utf-8"))
            except (ValueError, OSError):
                try:
                    holder = json.loads(stream.read(4096))
                except (ValueError, OSError):
                    holder = None
            return {
                "residency": resident,
                "capacity": 1,
                "busy": True,
                "holder": holder,
                "scope": "managed heavy operations",
            }
        return idle


def admitted(owner, *, checkpoint=None):
    """Wrap the owner boundary, including direct API calls; nested calls reuse it."""

    def decorate(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            check = (lambda: checkpoint(*args, **kwargs)) if checkpoint else None
            with heavy_lease(owner, fn.__name__, checkpoint=check):
                return fn(*args, **kwargs)

        return run

    return decorate
