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
