"""Cross-process reservations for models that can outlive their compute lease."""

from contextlib import closing, contextmanager
import fcntl
import math
import os
from pathlib import Path
import resource
import sqlite3
import sys
import threading
import time
from uuid import uuid4

from .resource_admission import resource_directory


def _limit(name, default, minimum=0):
    value = int(os.environ.get(name, default))
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _live(lock):
    # The owner holds an exclusive lock for the lifetime of the model.
    # Shared probes cannot mistake another reader for an active owner.
    try:
        with lock.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


@contextmanager
def _ledger(directory):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(directory / "residents.sqlite3", timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS residents (
            id TEXT PRIMARY KEY, owner TEXT, model TEXT, mib INTEGER,
            uses INTEGER, last_used REAL, evict INTEGER DEFAULT 0)""")
        db.execute("""CREATE TABLE IF NOT EXISTS measurements (
            owner TEXT, model TEXT, peak_mib INTEGER, PRIMARY KEY(owner,model))""")
        for row in db.execute("SELECT id FROM residents").fetchall():
            lock = directory / (row["id"] + ".lock")
            if _live(lock):
                continue
            db.execute("DELETE FROM residents WHERE id=?", (row["id"],))
            lock.unlink(missing_ok=True)
        yield db
        db.commit()
    finally:
        db.close()


def _snapshot(directory):
    # Status must not compete for the writer slot while a model is loading.
    # Only the next writer reaps abandoned reservations.
    path = directory / "residents.sqlite3"
    if not path.exists():
        return [], []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        # The first writer may still be creating the tables in its transaction.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
            return [], []
        rows = []
        for row in db.execute(
            "SELECT id,owner,model,mib AS reserved_mib,uses AS active,evict AS unloading "
            "FROM residents ORDER BY owner,model"
        ):
            item = dict(row)
            lock = directory / (item.pop("id") + ".lock")
            if _live(lock):
                rows.append(item)
        peaks = [dict(row) for row in db.execute("SELECT * FROM measurements ORDER BY owner,model")]
        return rows, peaks


def resident_status(directory=None):
    rows, peaks = _snapshot(Path(directory or resource_directory()))
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (
        1024**2 if sys.platform == "darwin" else 1024
    )
    return {
        "models": rows,
        "observed_workers": peaks,
        "owner_process_peak_mib": round(rss, 1),
        "unmanaged_memory": "outside reservation accounting",
        "budget_mib": _limit("LISTENINGSTACK_MODEL_BUDGET_MIB", 24576, 1),
        "heavy_limit": _limit("LISTENINGSTACK_HEAVY_RESIDENTS", 1, 1),
        "heavy_threshold_mib": 6144,
        "scope": "managed reservations",
    }


class ResidentPool:
    def __init__(self, owner, *, directory=None, ttl=None):
        self.owner = owner
        self.directory = Path(directory or resource_directory())
        self.ttl = _limit("LISTENINGSTACK_MODEL_TTL_SECONDS", 60) if ttl is None else ttl
        self._local = {}
        self._mutex = threading.RLock()
        self._watcher = None

    def observe(self, model, peak_mib):
        if not isinstance(peak_mib, (float, int)) or not math.isfinite(peak_mib) or peak_mib <= 0:
            raise ValueError("Invalid worker peak")
        with _ledger(self.directory) as db:
            db.execute(
                """INSERT INTO measurements VALUES(?,?,?) ON CONFLICT(owner,model)
                          DO UPDATE SET peak_mib=MAX(peak_mib,excluded.peak_mib)""",
                (self.owner, model, math.ceil(peak_mib)),
            )

    def _claim(self, model, mib, unload):
        with self._mutex, _ledger(self.directory) as db:
            current = self._local.get(model)
            if current:
                updated = db.execute(
                    "UPDATE residents SET uses=uses+1 WHERE id=? AND evict=0", (current[0],)
                ).rowcount
                return bool(updated)
            measured = db.execute(
                "SELECT peak_mib FROM measurements WHERE owner=? AND model=?", (self.owner, model)
            ).fetchone()
            if measured:
                mib = max(mib, measured[0])
            budget = _limit("LISTENINGSTACK_MODEL_BUDGET_MIB", 24576, 1)
            slots = _limit("LISTENINGSTACK_HEAVY_RESIDENTS", 1, 1)
            if mib > budget:
                raise ValueError("Model exceeds the managed memory budget")
            rows = db.execute("SELECT * FROM residents ORDER BY last_used").fetchall()
            short = sum(r["mib"] for r in rows) + mib - budget
            heavy = sum(r["mib"] > 6144 for r in rows) + (mib > 6144) - slots
            if short > 0 or heavy > 0:
                for row in rows:
                    if row["uses"] or (short <= 0 and row["mib"] <= 6144):
                        continue
                    db.execute("UPDATE residents SET evict=1 WHERE id=?", (row["id"],))
                    short -= row["mib"]
                    heavy -= row["mib"] > 6144
                    if short <= 0 and heavy <= 0:
                        break
                return False
            identifier = uuid4().hex
            path = self.directory / (identifier + ".lock")
            handle = path.open("xb")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX)
                db.execute(
                    "INSERT INTO residents VALUES(?,?,?,?,1,?,0)",
                    (identifier, self.owner, model, mib, time.monotonic()),
                )
            except BaseException:
                handle.close()
                path.unlink(missing_ok=True)
                raise
            self._local[model] = identifier, handle, unload
            if unload is not None and self._watcher is None:
                self._watcher = threading.Thread(
                    target=self._watch, daemon=True, name="managed-model-residency"
                )
                self._watcher.start()
            return True

    def _release_idle(self, model, force=False):
        with self._mutex:
            if model not in self._local:
                return
            identifier, handle, unload = self._local[model]
            with _ledger(self.directory) as db:
                row = db.execute("SELECT * FROM residents WHERE id=?", (identifier,)).fetchone()
                if row["uses"] or not (
                    force or row["evict"] or time.monotonic() - row["last_used"] >= self.ttl
                ):
                    return
                db.execute("UPDATE residents SET evict=1 WHERE id=?", (identifier,))
            # Keep the reservation until the owner actually releases its model.
            if unload is not None:
                unload()
            with _ledger(self.directory) as db:
                db.execute("DELETE FROM residents WHERE id=?", (identifier,))
                handle.close()
                (self.directory / (identifier + ".lock")).unlink(missing_ok=True)
            del self._local[model]

    def _watch(self):
        import logging

        while True:
            time.sleep(0.2)
            with self._mutex:
                if not self._local:
                    self._watcher = None
                    return
                models = list(self._local)
            for model in models:
                try:
                    self._release_idle(model)
                except Exception:
                    logging.getLogger(__name__).exception("Idle model release failed")

    @contextmanager
    def use(self, model, mib, *, unload=None, checkpoint=None, timeout=120):
        if not isinstance(mib, (int, float)) or not math.isfinite(mib) or mib <= 0:
            raise ValueError("A positive peak reservation in MiB is required")
        deadline = time.monotonic() + timeout
        while True:
            if checkpoint:
                checkpoint()
            if self._claim(model, math.ceil(mib), unload):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Resident model budget is busy")
            time.sleep(0.05)
        failed = True
        try:
            yield
            failed = False
        finally:
            with self._mutex, _ledger(self.directory) as db:
                db.execute(
                    "UPDATE residents SET uses=uses-1,last_used=? WHERE id=?",
                    (time.monotonic(), self._local[model][0]),
                )
            if failed or unload is None or self.ttl == 0:
                self._release_idle(model, force=True)
