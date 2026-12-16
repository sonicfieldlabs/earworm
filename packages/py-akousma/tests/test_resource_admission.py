"""The heavy lease says how long a holder waited for it (24 September 2026)."""

import threading
import time

from akousma import resource_admission as admission


def test_the_wait_behind_another_holder_is_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path))
    held = threading.Event()
    release = threading.Event()

    def holder():
        with admission.heavy_lease("oida", "generate"):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    threading.Timer(0.4, release.set).start()
    with admission.heavy_lease("germ", "generate"):
        waited = admission.last_wait_seconds()
    thread.join()
    assert waited is not None and 0.3 < waited < 3
    with admission.heavy_lease("germ", "generate"):
        assert admission.last_wait_seconds() < 0.3, "an uncontested lease records almost no wait"


def test_a_thread_that_never_waited_has_no_record():
    result = {}
    thread = threading.Thread(target=lambda: result.update(value=admission.last_wait_seconds()))
    thread.start()
    thread.join()
    assert result["value"] is None


def test_status_reads_committed_reservations_while_a_writer_is_busy(tmp_path):
    from contextlib import closing
    import sqlite3
    from akousma.residency import ResidentPool, resident_status

    pool = ResidentPool("oida", directory=tmp_path)
    pool.observe("moss", 100)
    with pool.use("moss", 90):
        with closing(sqlite3.connect(tmp_path / "residents.sqlite3")) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE residents SET uses=2")
            writer.execute("UPDATE measurements SET peak_mib=200")
            snapshot = resident_status(tmp_path)
            assert snapshot["models"][0]["active"] == 1
            assert snapshot["observed_workers"][0]["peak_mib"] == 100
            writer.rollback()


def test_status_during_first_writer_sees_an_empty_snapshot(tmp_path):
    from contextlib import closing
    import sqlite3
    from akousma.residency import resident_status

    with closing(sqlite3.connect(tmp_path / "residents.sqlite3")) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("CREATE TABLE residents (id TEXT PRIMARY KEY)")
        snapshot = resident_status(tmp_path)
        assert snapshot["models"] == []
        assert snapshot["observed_workers"] == []
        writer.rollback()


def test_status_never_creates_a_ledger_or_reaps_a_stale_record(tmp_path):
    from contextlib import closing
    import sqlite3
    from akousma.residency import ResidentPool, resident_status

    directory = tmp_path / "resource space #1"
    assert resident_status(directory)["models"] == []
    assert not directory.exists()
    pool = ResidentPool("germ", directory=directory)
    pool.observe("small", 10)
    lock = directory / "abandoned.lock"
    lock.touch()
    with closing(sqlite3.connect(directory / "residents.sqlite3")) as db:
        db.execute("INSERT INTO residents VALUES ('abandoned','oida','large',9000,1,0,0)")
        db.commit()
        assert resident_status(directory)["models"] == []
        assert lock.exists()
        assert db.execute("SELECT count(*) FROM residents").fetchone()[0] == 1
        with pool.use("next", 9000, timeout=0):
            assert not lock.exists()
            assert [row["model"] for row in resident_status(directory)["models"]] == ["next"]


def test_cross_owner_residency_active_idle_crash_and_cancellation(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    import threading
    import pytest
    from akousma.residency import ResidentPool, resident_status

    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path))
    resident = ResidentPool("oida", ttl=60)
    other = ResidentPool("germ")
    unloaded = threading.Event()
    with resident.use("large", 9000, unload=unloaded.set):
        with resident.use("large", 9000):
            assert resident_status()["models"][0]["active"] == 2
        with pytest.raises(TimeoutError):
            with other.use("other", 7000, timeout=0):
                pytest.fail("active model must not be evicted")
        assert not unloaded.is_set()

        def stop():
            raise InterruptedError()
        with pytest.raises(InterruptedError):
            with other.use("other", 7000, checkpoint=stop):
                pytest.fail()
        assert not unloaded.is_set()
    with other.use("other", 7000, timeout=3):
        assert unloaded.is_set()
        assert [r["owner"] for r in resident_status()["models"]] == ["germ"]
    assert not resident_status()["models"]
    code = """
import os,sys
from akousma.residency import ResidentPool
with ResidentPool("oida").use("crash", 10000):
    print("ready", flush=True)
    sys.stdin.readline()
    os._exit(9)
"""
    with subprocess.Popen([sys.executable, "-c", code], env=os.environ.copy(),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        assert child.stdout.readline().strip() == "ready"
        with pytest.raises(TimeoutError):
            with other.use("other", 7000, timeout=0):
                pytest.fail("second process acquired a heavy slot")
        child.communicate("crash\n", timeout=5)
        assert child.returncode == 9
    assert not resident_status()["models"]
    with other.use("other", 7000, timeout=0):
        assert len(resident_status()["models"]) == 1


def test_idle_lru_and_ttl_release(tmp_path, monkeypatch):
    from threading import Event
    from akousma.residency import ResidentPool, resident_status
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path))
    monkeypatch.setenv("LISTENINGSTACK_MODEL_BUDGET_MIB","12")
    pool = ResidentPool("germ", ttl=20)
    old, recent, expiry = Event(), Event(), Event()
    with pool.use("old", 5, unload=old.set):
        pass
    with pool.use("recent", 5, unload=recent.set):
        pass
    with pool.use("third", 4, timeout=3):
        assert old.is_set() and not recent.is_set()
    pool.ttl = 0
    assert recent.wait(2)
    short = ResidentPool("oida", ttl=0.01)
    with short.use("expires", 4, unload=expiry.set):
        pass
    assert expiry.wait(2)
    with short.use("next", 12, timeout=2):
        assert len(resident_status()["models"]) == 1


def test_previous_peak_raises_future_reservation(tmp_path):
    from akousma.residency import ResidentPool, resident_status
    ResidentPool("owner", directory=tmp_path).observe("test", 123.4)
    with ResidentPool("owner", directory=tmp_path).use("test", 80):
        assert resident_status(tmp_path)["models"][0]["reserved_mib"] == 124


def test_catalog_is_read_only_and_accounts_for_the_exact_worker(tmp_path, monkeypatch):
    from akousma.capabilities import reservation
    from akousma.residency import ResidentPool

    directory = tmp_path / "leases"
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(directory))
    monkeypatch.setenv("LISTENINGSTACK_MODEL_BUDGET_MIB", "16000")
    assert not admission.admission_status()["busy"]
    assert not directory.exists()
    pool = ResidentPool("a")
    pool.observe("worker", 16001)
    with pool.use("first", 7000):
        snapshot = admission.admission_status()
        assert reservation(snapshot, "a", "worker", 1)["residency"] == "over_budget"
        assert reservation(snapshot, "b", "worker", 1)["residency"] == "fits"
        assert reservation(snapshot, "a", "first", 7000, resident=True)["residency"] == "reuse"
        assert reservation(snapshot, "a", "second", 7000)["residency"] == "wait"
        snapshot["residency"]["models"][0]["active"] = 0
        assert reservation(snapshot, "a", "second", 7000)["residency"] == "eviction_required"
    assert not (directory / "heavy.lock").exists()
    with admission.heavy_lease("a", "run"):
        snapshot = admission.admission_status()
        assert reservation(snapshot, "b", "model", 1, heavy=True)["busy"]
        assert not reservation(snapshot, "b", "model", 1)["busy"]
