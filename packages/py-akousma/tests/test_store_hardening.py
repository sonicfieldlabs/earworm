"""Regression tests for SQLite concurrency, pagination, validation, and atomic leases."""
from __future__ import annotations

import hashlib
import math
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import akousma
import pytest
from akousma import AkousmataStore, capture, location, new_akousma
from akousma import resource_admission as admission
from akousma.auditum_view import AUDITUM_VIEW_CONTRACT, FORGETTING_RECEIPT_CONTRACT, auditum_view
from akousma.listening_circuit import empty_run_memory


def test_tag_query_pagination_and_like_wildcards(tmp_path):
    with AkousmataStore(tmp_path) as store:
        # Insert 10 records that mention "50%_noise" in summary ONLY (not in tags)
        # interleaved with 6 records that actually carry the tag "50%_noise"
        # and 4 records that carry a lookalike tag "50X_noise".
        tagged_ids = []
        for idx in range(20):
            if idx % 3 == 0 and len(tagged_ids) < 6:
                tags = ["50%_noise"]
                summary = "tagged record"
            elif idx % 4 == 1:
                tags = ["50X_noise"]
                summary = 'mentions "50%_noise" in text'
            else:
                tags = ["other"]
                summary = 'mentions "50%_noise" in summary'
            rec = new_akousma(
                audio={"asset_id": f"a-{idx}"},
                originating_app="earworm-test",
                tags=tags,
                summary=summary,
            )
            rec["created_at"] = f"2026-12-01T00:00:{idx:02d}Z"
            store.put(rec)
            if tags == ["50%_noise"]:
                tagged_ids.append(rec["akousma_id"])

        page1 = store.query(tag="50%_noise", limit=2, offset=0)
        page2 = store.query(tag="50%_noise", limit=2, offset=2)
        page3 = store.query(tag="50%_noise", limit=2, offset=4)
        page4 = store.query(tag="50%_noise", limit=2, offset=6)
        assert [len(page1), len(page2), len(page3), len(page4)] == [2, 2, 2, 0]
        got_ids = [r["akousma_id"] for page in (page1, page2, page3) for r in page]
        assert got_ids == list(reversed(tagged_ids))


def test_location_and_capture_reject_non_finite_and_negative_values():
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            location(bad, 0.0)
        with pytest.raises(ValueError):
            location(0.0, bad)
        with pytest.raises(ValueError):
            location(0.0, 0.0, accuracy_m=bad)
        with pytest.raises(ValueError):
            location(0.0, 0.0, altitude_m=bad)
        with pytest.raises(ValueError):
            capture("past", seconds=bad)
    with pytest.raises(ValueError):
        location(0.0, 0.0, accuracy_m=-1.0)
    with pytest.raises(ValueError):
        capture("past", seconds=-0.5)
    with pytest.raises(ValueError):
        location(True, 0.0)
    with pytest.raises(ValueError):
        capture("past", seconds=True)


def test_forget_with_receipt_preserves_audio_when_commit_fails(tmp_path):
    with AkousmataStore(tmp_path) as store:
        data = b"audio-preserved-on-rollback"
        uri = store.put_audio(data, ext="wav")
        digest = hashlib.sha256(data).hexdigest()
        rec = new_akousma(
            audio={"asset_id": "a1", "uri": uri, "content_hash": f"sha256:{digest}"},
            originating_app="earworm-test",
        )
        store.put(rec)
        path = store.resolve_uri(uri)
        assert path is not None and path.exists()

        class FailingConn:
            def __init__(self, real):
                self._real = real

            def __getattr__(self, name):
                return getattr(self._real, name)

            def commit(self):
                raise sqlite3.OperationalError("simulated commit failure")

        real_conn = store.conn
        store.conn = FailingConn(real_conn)
        try:
            with pytest.raises(sqlite3.OperationalError, match="simulated commit failure"):
                store.forget_with_receipt(rec["akousma_id"], delete_audio=True)
        finally:
            store.conn = real_conn

        assert path.exists()
        assert store.get(rec["akousma_id"]) is not None
        assert store.forgotten(rec["akousma_id"]) is None


def test_put_run_memory_cas_serializes_concurrent_writers(tmp_path):
    with AkousmataStore(tmp_path) as setup_store:
        base = empty_run_memory("sess-concurrent", "2026-12-01T11:59:00Z")
        setup_store.put_run_memory(base, expected_revision=None)

    barrier = threading.Barrier(2)

    def writer(ts: str) -> str:
        with AkousmataStore(tmp_path) as conn_store:
            mem = conn_store.run_memory("sess-concurrent")
            assert mem is not None
            updated = dict(mem)
            updated["revision"] = 1
            updated["updated_at"] = ts
            barrier.wait(timeout=5)
            try:
                conn_store.put_run_memory(updated, expected_revision=0)
                return "ok"
            except ValueError as exc:
                assert "is at revision" in str(exc)
                return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(
            f.result(timeout=10)
            for f in (
                pool.submit(writer, "2026-12-01T12:00:01Z"),
                pool.submit(writer, "2026-12-01T12:00:02Z"),
            )
        )
    assert results == ["conflict", "ok"]


def test_resolve_uri_verify_false_skips_rehash_but_blocks_symlinks(tmp_path):
    with AkousmataStore(tmp_path) as store:
        data = b"fast-range-bytes"
        uri = store.put_audio(data, ext="wav")
        digest = hashlib.sha256(data).hexdigest()
        with patch.object(akousma, "sha256", side_effect=AssertionError("should not hash when verify=False")):
            path = store.resolve_uri(uri, content_hash=f"sha256:{digest}", verify=False)
        assert path is not None and path.exists()
        alias = path.with_suffix(".flac")
        alias.symlink_to(path)
        assert store.resolve_uri(uri.replace(".wav", ".flac"), verify=False) is None


def test_heavy_lease_atomic_holder_status(tmp_path, monkeypatch):
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path))
    held = threading.Event()
    release = threading.Event()

    def holder():
        with admission.heavy_lease("oida", "listen"):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    try:
        st = admission.admission_status()
        assert st["busy"] is True
        assert st["holder"]["owner"] == "oida"
        assert st["holder"]["capability"] == "listen"
    finally:
        release.set()
        t.join(timeout=5)
    assert admission.admission_status()["busy"] is False


def test_auditum_view_supports_schema_19():
    rec19 = {
        "akousma_id": "akm_01JTEST1900000000000000000",
        "schema_version": "1.9.0",
        "created_at": "2026-12-01T12:00:00Z",
        "provenance": {
            "source_type": "recorded",
            "origin": "file",
            "originating_app": "earworm-test",
            "created_at": "2026-12-01T12:00:00Z",
        },
        "audio": {"asset_id": "asset-19"},
        "listening": {},
        "lineage": {"parent_akousma_ids": ["ak_missing"]},
        "tags": [],
        "annotations": {},
        "extensions": {},
    }
    view = auditum_view(
        rec19["akousma_id"],
        read_record=lambda rid: rec19 if rid == rec19["akousma_id"] else None,
        read_receipt=lambda _rid: None,
        can_read=lambda _rid: True,
        supported_contracts=[AUDITUM_VIEW_CONTRACT, FORGETTING_RECEIPT_CONTRACT],
    )
    assert view["state"] == "available"
    assert view["references"] == [{"record_ref": "ak_missing", "state": "unavailable"}]
