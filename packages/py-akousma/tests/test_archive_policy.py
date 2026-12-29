"""Cross-version identity, disclosure policy and durable archive lifecycle."""
import base64
import hashlib
import io
import json
import wave
from pathlib import Path

import auditum
import pytest

from akousma import AkousmataStore, auditum_public_evidence, fold_overlays, new_akousma
from akousma import auditum_bridge as bridge

ROOT = Path(__file__).resolve().parents[3]
VECTORS = ROOT.parent / "auditum-record/conformance/vectors"


def base(**kwargs):
    return new_akousma(audio={"asset_id": "a", **kwargs}, originating_app="oida")


@pytest.mark.parametrize("path", [
    *sorted((ROOT / "tests/fixtures").glob("*.akousma.json")),
    *[ROOT / "tests/contracts/evolution" / name for name in ("decision.json", "report.json", "research.json")],
    ROOT / "tests/contracts/representations/record-19.json",
], ids=lambda p: p.name)
def test_lossless_roundtrip(path):
    record = json.loads(path.read_text())
    archive = bridge.akousma_to_auditum(record)
    assert bridge.auditum_to_akousma(archive, verify_legacy_digest=True) == record
    if path.name == "oida-covenant-listen.akousma.json":
        assert bridge.canonical_legacy_sha256(record) == "22d18860e122b3ad132e2d20b44e3ebe9eb03f3bc865914c4a2a362e747cea11"


def test_destination_policy_and_recursive_isolation(tmp_path):
    r = base(uri="file:///secret.wav", content_hash="sha256:" + "a"*64)
    r["extensions"] = {
        "akousmata.app": {"human_record": {"privacy": "private", "owner_listener_id": "secret-id"}},
        "oida.native-policy": {"covenant": {"id": "ref", "prose": "secret-covenant"}},
        "other": [{"location": {"label": "secret-place"}, "human_akousma_id": "secret-id",
                   "transcript": "secret-words", "features": list(range(6000))}],
    }
    r["listening"] = {"human.note": {"summary": "secret-note", "payload": {
        "hearing_evidence": {"confirmed": False}, "notes": "secret-notes", "place": "secret-place"}}}
    for projection in ("redacted", "absent", "thin"):
        out = tmp_path / f"{projection}.auditum"
        bridge.akousma_to_auditum(
            r,
            output_path=out,
            target_projection=projection,
            strip_audiences=["other"],
            external_resolvers=["cas:sha256:" + "a"*64],
            export_context={"allow_unverified_external_policy": True},
        )
        c = auditum.load_container(out)
        assert not any(k.startswith(("disclosures/", "features/")) for k in c.payloads)
        data = b"".join(c.payloads.values())
        assert b"secret" not in data and b'"basis":"observed"' not in data
        assert "secret" not in json.dumps(auditum_public_evidence(out))
    with pytest.raises(auditum.AuditumError):
        bridge.akousma_to_auditum(r, local_only=False)


def test_nested_transactions_and_changes(tmp_path):
    with AkousmataStore(tmp_path) as st:
        r = base()
        rid = st.put(r)
        st.append_overlay(rid, kind="annotation", payload={"location_set": {"lat": 0, "lon": 1}})
        raw = st.export_record_as_auditum(rid)
        s = st.put_auditum(raw)
        path = st.root / s["archive_path"]
        gid = s["genesis_id"]
        seq = st.change_sequence()
        assert [x["event"] for x in st.changes_since()] == ["record", "overlay", "archive"]
        st.put_auditum(raw)
        assert st.change_sequence() == seq
        st.conn.execute("BEGIN IMMEDIATE")
        st.forget_auditum(gid)
        assert st.get_auditum(gid) is None and path.exists() and st.forgotten(gid)
        st.conn.rollback()
        assert path.exists() and not st.forgotten(gid)
        st.conn.execute("BEGIN IMMEDIATE")
        st.forget(rid)
        assert not st.list_auditums() and path.exists()
        st.conn.rollback()
        assert st.read_auditum_bytes(gid) == raw
        st.forget(rid)
        assert not path.exists() and st.read_auditum_bytes(gid) is None
        assert st.change_sequence() > seq
        with pytest.raises(ValueError, match="forgotten"):
            st.put_auditum(raw)


def test_secondary_identity_and_receipt_filter(tmp_path):
    with AkousmataStore(tmp_path) as st:
        rid = st.put(base())
        for key in ("a", "b"):
            bundle = tmp_path / key
            auditum.init_bundle(bundle, subject=key, logical_ids=["urn:sfl:akousma:other", "urn:sfl:akousma:" + rid])
            summary = st.put_auditum(bundle)
        st.conn.execute("BEGIN IMMEDIATE")
        st.conn.execute("INSERT INTO forgetting_receipts VALUES (?,?,?,?,?,?)",
                        ("id", rid, "2026-01-01", "actor", "reason", "{}"))
        assert st.list_auditums() == [] and st.get_auditum(summary["genesis_id"]) is None
        st.conn.rollback()
        st.forget(rid)
        assert st.conn.execute("SELECT count(*) FROM auditum_records").fetchone()[0] == 0


@pytest.mark.skipif(not VECTORS.is_dir(), reason="Optional upstream conformance vectors unavailable")
def test_persistent_history(tmp_path):
    with AkousmataStore(tmp_path) as st:
        cut = next(VECTORS.glob("pos-07-*"))
        s = st.put_auditum(cut)
        assert s["pruning"] == "declared_pruned" and not st._auditum_tombstone_registry()
        gid = s["genesis_id"]
        approval = (gid, s["forgetting_tombstones"][0]["layer_id"], "encounter")
        assert st.put_auditum(cut, approved_pruning=[approval])["pruning"] == "authorized_pruned"
        st.forget_auditum(gid)
        assert st._auditum_tombstone_registry()[gid]["pruned_layer_ids"]
        grant, revocation = [next(VECTORS.glob(f"pos-{v}-*")) for v in ("13", "14")]
        prev = st.put_auditum(grant)
        path = st.root / prev["archive_path"]
        st.conn.execute("BEGIN IMMEDIATE")
        st.put_auditum(revocation)
        assert path.exists()
        st.conn.commit()
        assert not path.exists()
    with AkousmataStore(tmp_path) as st:
        with pytest.raises(ValueError, match="Stale"):
            st.put_auditum(grant)
        assert st.read_auditum_bytes(prev["genesis_id"]) == revocation.read_bytes()


def test_transfer_and_rollback(tmp_path):
    with AkousmataStore(tmp_path / "one") as source, AkousmataStore(tmp_path / "two") as target:
        r = base(uri="file:///creator.wav")
        rid = source.put(r)
        source.append_overlay(rid, kind="summary_rename", payload={"summary": "first"})
        source.append_overlay(rid, kind="summary_rename", payload={"summary": "second"},
                              created_at="2001-01-01T00:00:00+00:00")
        raw = source.export_record_as_auditum(rid)
        target.conn.execute("BEGIN IMMEDIATE")
        target.put_auditum(raw, import_akousma=True)
        assert target.conn.in_transaction
        target.conn.rollback()
        assert not list(target.auditum_dir.rglob("*.auditum")) and not target.get(rid)
        target.put_auditum(raw, import_akousma=True)
        assert "uri" not in target.get(rid)["audio"]
        assert target.list_overlays(rid) == source.list_overlays(rid)
        assert target.effective_record(rid)["summary"] == "second"
        assert "summary" not in target.get(rid)
        with pytest.raises(ValueError, match="cycle"):
            fold_overlays(r, [{"overlay_id": "a", "parent_overlay_ids": ["a"]}])


def test_admission_and_bounded_input(tmp_path, monkeypatch):
    with AkousmataStore(tmp_path) as st:
        for version in ("1.8.0", "1.9.0"):
            r = dict(base(), schema_version=version)
            with pytest.raises(ValueError, match="adapter"):
                st.put_auditum(bridge.akousma_to_auditum(r), import_akousma=True)
        r = base()
        st.put(dict(r, summary="existing"))
        with pytest.raises(ValueError, match="conflict"):
            st.put_auditum(bridge.akousma_to_auditum(r), import_akousma=True)
        assert not st.list_auditums()
        monkeypatch.setattr(bridge, "MAX_ARCHIVE_BYTES", 5)
        with pytest.raises(ValueError, match="limit"):
            st.put_auditum(b"too large")


def test_media_is_never_implicitly_trusted(tmp_path):
    data = b"sample"
    digest = hashlib.sha256(data).hexdigest()
    with AkousmataStore(tmp_path / "one") as source, AkousmataStore(tmp_path / "two") as target:
        uri = source.put_audio(data)
        r = base(uri=uri, content_hash="sha256:" + digest)
        raw = bridge.akousma_to_auditum(r, store=source)
        with pytest.raises(PermissionError):
            target.put_auditum(raw, import_akousma=True)
        assert not target.list_auditums() and not target.resolve_uri(uri).exists()
        target.approve_auditum_media(hashlib.sha256(raw).hexdigest(), audience="owner_local", local_snapshot=True)
        target.conn.execute("BEGIN IMMEDIATE")
        target.put_auditum(raw, import_akousma=True)
        assert target.resolve_uri(uri).read_bytes() == data
        target.conn.rollback()
        assert not target.resolve_uri(uri).exists()
        target.put_audio(data)
        for status in ("withheld", "absent", "ephemeral_local"):
            item = base(uri=uri, content_hash="sha256:" + digest)
            raw = bridge.akousma_to_auditum(item, store=source, media_status=status)
            target.put_auditum(raw, import_akousma=True)
            assert "uri" not in target.get(item["akousma_id"])["audio"]


def test_profile_designates_one_media_object(tmp_path):
    data = b"designated"
    digest = hashlib.sha256(data).hexdigest()
    r = base(content_hash="sha256:" + digest)
    profile = dict(r, profile=bridge.AUDITUM_AKOUSMA_PROFILE_ID,
                   audio_meta={**r["audio"], "media_ref_id": "first"})
    profile.pop("audio")
    directory = tmp_path / "bundle"
    auditum.init_bundle(directory, subject="Two objects", profiles=["auditum.core/1", bridge.AUDITUM_AKOUSMA_PROFILE_ID],
                        media_files=[("first", data, "wav", "audio/wav"), ("last", b"other", "wav", "audio/wav")],
                        ext={bridge.AUDITUM_AKOUSMA_PROFILE_ID: profile})
    raw = auditum.pack(directory, tmp_path / "two.auditum").read_bytes()
    with AkousmataStore(tmp_path / "target") as target:
        target.approve_auditum_media(hashlib.sha256(raw).hexdigest(), audience="owner_local", local_snapshot=True)
        s = target.put_auditum(raw, import_akousma=True)
        assert target.verified_auditum(s["genesis_id"])[0] == s
        audio = target.get(r["akousma_id"])["audio"]
        assert target.resolve_uri(audio["uri"]).read_bytes() == data
        assert len(list(target.objects_dir.rglob("*.wav"))) == 1


def test_overlay_identity_checked_before_commit(tmp_path):
    r = base()
    with AkousmataStore(tmp_path) as st:
        rid = st.put(r)
        bad = st.append_overlay(rid, kind="summary_rename", payload={"summary": "curation"})
        bad["payload"]["summary"] = "unexpected"
        raw = bridge.akousma_to_auditum(r, overlays=[bad])
        with pytest.raises(ValueError, match="overlay identity"):
            st.put_auditum(raw, import_akousma=True)
        assert not st.list_auditums()
        assert st.get(rid) == r


def release_successor(bundle, summary, *, revoked, at, audience="research"):
    release = {
        "kind": "governance", "subtype": "media_release", "authority": "steward",
        "media_releases": [{
            "genesis_id": summary["genesis_id"], "media_sha256": summary["media"][0]["sha256"],
            "audience": audience, "authorized_by": "steward", "basis": "host decision", "revoked": revoked,
        }],
    }
    return auditum.append_layer(bundle, release, created_at=at)[0]


def test_revoked_successor_and_scoped_approvals(tmp_path):
    data = b"sample"
    digest = hashlib.sha256(data).hexdigest()
    bundle = tmp_path / "bundle"
    with AkousmataStore(tmp_path / "source") as source, AkousmataStore(tmp_path / "host") as host:
        r = base(uri=source.put_audio(data), content_hash="sha256:" + digest)
        r["created_at"] = "2020-01-01T00:00:00Z"
        rid = source.put(r)
        opts = dict(media_release_audience="research", media_release_authority="steward")
        source.export_record_as_auditum(rid, bundle, **opts)
        grant = host.put_auditum(bundle)
        gid = grant["genesis_id"]
        ids = grant["head_ids"]
        host.approve_auditum_media(grant["archive_sha256"], audience="research", receipt_ids=ids)
        _, _, _, original_layers, _ = host.verified_auditum(gid)
        assert host.media_authorization(grant, original_layers, digest)[0] == []
        assert host.media_authorization(grant, original_layers, digest, audience="research")[0] == ["research"]
        with pytest.raises(PermissionError):
            host.put_auditum(bundle, import_akousma=True)
        host.put_auditum(bundle, import_akousma=True, audience="research")
        before = host.get(rid)
        assert not host.canonical_media_allowed(rid, digest)
        assert host.canonical_media_allowed(rid, digest, audience="research")
        with pytest.raises(ValueError, match="host-approved"):
            host.export_record_as_auditum(rid)
        assert host.export_record_as_auditum(rid, **opts)
        rev = release_successor(bundle, grant, revoked=True, at="2020-01-02T00:00:00Z")
        result = host.put_auditum(bundle, import_akousma=True, audience="research")
        assert result["canonical_admission"] == "revocation_only"
        assert host.get(rid) == before
        assert not host.canonical_media_allowed(rid, digest, audience="research")
        assert host.media_authorization(grant, original_layers, digest, audience="research")[0] == []
        assert host.media_revoked(rid, digest) and host.media_revoked(None, digest, genesis_id=gid)
        assert not host.media_revoked(rid, digest, audience="unrelated")
        for projection in ("full", "redacted", "thin"):
            with pytest.raises(ValueError, match="revoked"):
                host.export_record_as_auditum(rid, target_projection=projection, **opts)
        # A consent edit produces a different genesis. It cannot reset the binding.
        updated = host.get(rid)
        updated["provenance"]["consent_status"] = "owned"
        host.put(updated)
        with pytest.raises(ValueError, match="revoked"):
            bridge.akousma_to_auditum(updated, store=host, **opts)
        assert host.export_record_as_auditum(rid, include_audio=False)
        renewal = release_successor(bundle, grant, revoked=False, at="2020-01-03T00:00:00Z")
        successor = host.put_auditum(bundle)
        assert host.media_revoked(rid, digest, audience="research")
        host.approve_auditum_media(successor["archive_sha256"], audience="research",
                                   receipt_ids=[*ids, rev, renewal])
        assert not host.media_revoked(rid, digest, audience="research")
        assert host.canonical_media_allowed(rid, digest, audience="research")
        assert not host.canonical_media_allowed(rid, digest)
        assert host.media_revoked(rid, digest, audience="research", for_export=True)


def test_withdrawal_and_unrelated_approved_grant_do_not_replay_canonical_admission(tmp_path):
    data = b"recording"
    digest = hashlib.sha256(data).hexdigest()
    bundle = tmp_path / "bundle"
    with AkousmataStore(tmp_path / "host") as host:
        item = base(uri=host.put_audio(data), content_hash="sha256:" + digest)
        item["created_at"] = "2020-01-01T00:00:00Z"
        rid = host.put(item)
        host.export_record_as_auditum(rid, bundle, media_release_audience="research",
                                      media_release_authority="steward")
        original = host.put_auditum(bundle)
        revised = host.get(rid)
        revised["provenance"]["rights_note"] = "later rights decision"
        host.put(revised)
        release_successor(bundle, original, revoked=True, at="2020-01-02T00:00:00Z")
        other = release_successor(bundle, original, audience="public", revoked=False, at="2020-01-03T00:00:00Z")
        raw = auditum.pack(bundle, tmp_path / "successor.auditum").read_bytes()
        host.approve_auditum_media(hashlib.sha256(raw).hexdigest(), audience="public", receipt_ids=[other])
        result = host.put_auditum(raw, import_akousma=True, audience="public")
        assert result["canonical_admission"] == "revocation_only"
        assert host.get(rid) == revised
        assert host.media_revoked(rid, digest, audience="research")
        _, _, _, layers, _ = host.verified_auditum(result["genesis_id"])
        assert host.media_authorization(result, layers, digest, audience="public")[0] == ["public"]


@pytest.mark.parametrize("identity", ["genesis", "profile", "secondary", "urn"])
def test_archive_only_forget_with_commit_and_rollback(tmp_path, identity):
    bundle = tmp_path / "bundle"
    if identity == "profile":
        account = base()
        bridge.akousma_to_auditum(account, output_path=bundle)
    else:
        auditum.init_bundle(bundle, subject="Archive only", logical_ids=[
            "urn:sfl:akousma:first", "urn:sfl:akousma:second"])
    with AkousmataStore(tmp_path / "store") as st:
        item = st.put_auditum(bundle)
        gid = item["genesis_id"]
        key = {"genesis": gid, "profile": item["akousma_id"], "secondary": "second",
               "urn": "urn:sfl:akousma:second"}[identity]
        path = st.root / item["archive_path"]
        st.conn.execute("BEGIN IMMEDIATE")
        assert st.forget(key, delete_audio=True) and st.conn.in_transaction
        assert path.is_file() and st.get_auditum(gid) is None
        st.conn.rollback()
        assert st.read_auditum_bytes(gid) and not st.forgetting_receipts()
        assert st.forget(key)
        assert st.forgotten(key.removeprefix("urn:sfl:akousma:"))
        assert not path.exists() and st.list_auditums() == []
        assert not st.forget(key)
        with pytest.raises(ValueError, match="forgotten|forgetting"):
            st.put_auditum(bundle)


def test_post_commit_cleanup_follows_savepoints(tmp_path):
    with AkousmataStore(tmp_path) as store:
        called = []
        with store.write_transaction():
            store.conn.defer_after_commit(lambda: called.append("outer"))
            with pytest.raises(ValueError):
                with store.write_transaction():
                    store.conn.defer_after_commit(lambda: called.append("rolled back"))
                    raise ValueError("rollback")
            assert called == []
        assert called == ["outer"]
        store.conn.execute("BEGIN")
        store.conn.defer_after_commit(lambda: called.append("rollback"))
        store.conn.rollback()
        assert called == ["outer"]


@pytest.mark.parametrize("fixture", ["oida-covenant-listen", "oida-remote-walk"])
def test_small_features_require_destination_approval(tmp_path, fixture):
    r = json.loads((ROOT / "tests/fixtures" / (fixture + ".akousma.json")).read_text())
    r.setdefault("extensions", {})["analysis"] = {"similarityVector": [0.85741, 0.0613]}
    for projection in ("redacted", "absent"):
        out = tmp_path / (projection + ".auditum")
        bridge.akousma_to_auditum(
            r,
            output_path=out,
            include_audio=False,
            offload_features=False,
            target_projection=projection,
            export_context={"allow_unverified_external_policy": True},
        )
        c = auditum.load_container(out)
        assert not any(path.startswith("features/") for path in c.payloads)
        assert b"0.85741" not in b"".join(c.payloads.values())
        assert b"rms_dbfs" not in b"".join(c.payloads.values())
    full = bridge.akousma_to_auditum(r)
    assert bridge.auditum_to_akousma(full, verify_legacy_digest=True) == r
    digest = hashlib.sha256(b"[0.85741,0.0613]").hexdigest()
    approved = tmp_path / "approved.auditum"
    bridge.akousma_to_auditum(
        r,
        output_path=approved,
        target_projection="redacted",
        export_context={"approved_feature": [digest], "allow_unverified_external_policy": True},
    )
    assert auditum.load_container(approved).payloads[f"features/sha256/{digest}.json"] == b"[0.85741,0.0613]"


def test_private_account_overlay_body_isolated(tmp_path):
    with AkousmataStore(tmp_path / "store") as store:
        r = base()
        r["extensions"]["akousmata.app"] = {"human_record": {"visibility": "private"}}
        rid = store.put(r)
        overlay = store.append_overlay(rid, kind="summary_rename", actor="private-listener", reason="private-reason",
            payload={"summary": "private-summary", "akousmata_curation": {"summary_set": "private-edit",
                     "annotations_patch": {"notes": "private-note", "place": "private-place"}}})
        for projection in ("full", "redacted", "absent"):
            out = tmp_path / (projection + ".auditum")
            store.export_record_as_auditum(rid, out, target_projection=projection)
            c = auditum.load_container(out)
            for path, blob in c.payloads.items():
                if projection != "full" or not path.startswith("disclosures/"):
                    assert b"private-" not in blob
            if projection == "full":
                assert bridge.auditum_extract_overlays(out) == [overlay]


def test_quarantined_locator_and_consent_history_is_portable(tmp_path):
    with AkousmataStore(tmp_path / "a") as first, AkousmataStore(tmp_path / "b") as second, \
            AkousmataStore(tmp_path / "c") as third, AkousmataStore(tmp_path / "d") as fourth:
        record = base(uri="file:///source-only.wav")
        rid = first.put(record)
        original = first.append_overlay(rid, kind="summary_rename", payload={"summary": "first"})
        second.put_auditum(first.export_record_as_auditum(rid), import_akousma=True)
        assert "uri" not in second.get(rid)["audio"]
        second.append_overlay(rid, kind="summary_rename", payload={"summary": "second"})
        after = second.get(rid)
        after["provenance"].update(consent_status="owned", rights_note="approved")
        after["extensions"]["akousmata.app"] = {"consent_set_by": "human"}
        second.put(after)
        for sender, recipient in ((second, third), (third, fourth)):
            raw = sender.export_record_as_auditum(rid)
            recipient.put_auditum(raw, import_akousma=True)
            assert recipient.get(rid) == after
            assert recipient.list_overlays(rid) == second.list_overlays(rid)
            assert original in recipient.list_overlays(rid)
            assert recipient.effective_record(rid)["summary"] == "second"
        # A digest detached from the demonstrated prior fields is never accepted.
        third.conn.execute("UPDATE overlay_target_history SET fields_json='{}' WHERE target_sha256=?",
                           (original["target_record_sha256"],))
        with pytest.raises(ValueError, match="target proof"):
            third.export_record_as_auditum(rid)


def test_changed_since_integer_cursor_includes_historical_edits(tmp_path):
    with AkousmataStore(tmp_path) as store:
        recent = dict(base(), created_at="2025-01-01T00:00:00Z")
        rid = store.put(recent)
        start = store.change_sequence()
        old = dict(base(), created_at="2020-01-01T00:00:00Z")
        store.put_auditum(bridge.akousma_to_auditum(old), import_akousma=True)
        store.append_overlay(rid, kind="summary_rename", payload={"summary": "updated"})
        [(cursor, first)] = store.changed_since(sequence=start, limit=1, with_sequence=True)
        assert first == old and cursor > start
        [edited] = store.changed_since(cursor)
        assert edited["summary"] == "updated"
        assert not store.changed_since(store.change_sequence())
        assert not store.changed_since(recent["created_at"])


def test_verified_withdrawal_precedes_first_index_and_canonical_admission(tmp_path):
    bundle = tmp_path / "bundle"
    original = tmp_path / "original.auditum"
    data = b"research"
    digest = hashlib.sha256(data).hexdigest()
    with AkousmataStore(tmp_path / "host") as host:
        item = base(uri=host.put_audio(data), content_hash="sha256:" + digest)
        item["created_at"] = "2020-01-01T00:00:00Z"
        rid = host.put(item)
        host.export_record_as_auditum(rid, bundle, media_release_audience="research",
                                      media_release_authority="steward")
        auditum.pack(bundle, original)
        grant = bridge.auditum_summary_for_index(original)
        gid = grant["genesis_id"]
        host.approve_auditum_media(grant["archive_sha256"], audience="research", receipt_ids=grant["head_ids"])
        assert host.get_auditum(gid) is None
        release_successor(bundle, grant, revoked=True, at="2020-01-02T00:00:00Z")
        result = host.put_auditum(bundle, import_akousma=True, audience="research")
        assert result["canonical_admission"] == "revocation_only"
        assert host.get(rid) == item
    with AkousmataStore(tmp_path / "host") as reopened:
        assert reopened.media_revoked(rid, digest, audience="research")
        with pytest.raises(ValueError, match="Stale"):
            reopened.put_auditum(original)
        assert reopened.get_auditum(gid)["archive_sha256"] == result["archive_sha256"]
        with pytest.raises(ValueError, match="revoked"):
            reopened.export_record_as_auditum(rid, media_release_audience="research")


@pytest.mark.parametrize("fixture", ["oida-covenant-listen", "oida-remote-walk"])
def test_vectors_in_open_record_fields_are_never_inline(tmp_path, fixture):
    record = json.loads((ROOT / "tests/fixtures" / (fixture + ".akousma.json")).read_text())
    record["similarityVector"] = [0.912371, 0.312372]
    record["capture"] = {"direction": "live", "seconds": 30, "analysis": {"unknown": [0.912373, 0.312374]}}
    record["unrecognized"] = [{"metadata": "keep"}, [0.912375, 0.312376]]
    record.setdefault("extensions", {})["analysis"] = {"items": [[0.912377], [0.312378]]}
    record.setdefault("annotations", {})["weights"] = [0.912379, 0.312380]
    with AkousmataStore(tmp_path / "store") as store:
        rid = store.put(record)
        store.append_overlay(rid, kind="annotation", payload={"data": ["custom", [0.912381, 0.312382]]})
        for projection in ("redacted", "absent", "thin"):
            out = tmp_path / (projection + ".auditum")
            store.export_record_as_auditum(
                rid,
                out,
                target_projection=projection,
                offload_features=False,
                external_resolvers=["cas:" + record["audio"]["content_hash"]],
                export_context={"allow_unverified_external_policy": True},
            )
            container = auditum.load_container(out)
            assert not any(k.startswith(("features/", "disclosures/")) for k in container.payloads)
            contents = b"".join(container.payloads.values())
            assert b"0.9123" not in contents and b"0.3123" not in contents
            layers, _ = bridge._extract_layers_and_disclosures(container)
            profile = layers[container.manifest["genesis_id"]]["ext"][bridge.AUDITUM_AKOUSMA_PROFILE_ID]
            assert profile["capture"]["seconds"] == 30
            assert profile["extra_top_level"]["unrecognized"][0]["metadata"] == "keep"
            assert profile["extra_top_level"]["similarityVector"]["$auditum_feature_ref"]
        full = store.export_record_as_auditum(rid)
        assert bridge.auditum_to_akousma(full, verify_legacy_digest=True) == record
        assert bridge.auditum_extract_overlays(full) == store.list_overlays(rid)
        digest = hashlib.sha256(b"[0.912371,0.312372]").hexdigest()
        approved = tmp_path / "approved.auditum"
        store.export_record_as_auditum(
            rid,
            approved,
            target_projection="redacted",
            approved_features=[digest],
            export_context={"allow_unverified_external_policy": True},
        )
        container = auditum.load_container(approved)
        assert [p for p in container.payloads if p.startswith("features/")] == [f"features/sha256/{digest}.json"]
        assert all(b"0.9123" not in v for k, v in container.payloads.items() if not k.startswith("features/"))


def legacy_layout(store, *, empty_tables):
    """Keep the pre-binding archive, grant, change, receipt and canonical tables intact."""
    db = store.conn
    db.execute("DROP TABLE auditum_materialized")
    if empty_tables:
        # An intermediate release created these tables without migrating existing rows.
        db.execute("""CREATE TABLE auditum_materialized (
            akousma_id TEXT PRIMARY KEY, genesis_id TEXT NOT NULL, digest TEXT NOT NULL)""")
        db.execute("DELETE FROM overlay_target_history")
    else:
        db.execute("DROP TABLE auditum_identities")
        db.execute("DROP TABLE overlay_target_history")
    db.commit()


@pytest.mark.parametrize("empty_tables", [False, True])
def test_upgrade_binds_previously_materialized_scoped_audio(tmp_path, empty_tables):
    data = b"scoped recording"
    digest = hashlib.sha256(data).hexdigest()
    root = tmp_path / "legacy"
    with AkousmataStore(tmp_path / "source") as source, AkousmataStore(root) as host:
        record = base(uri=source.put_audio(data), content_hash="sha256:" + digest)
        rid = source.put(record)
        archive = source.export_record_as_auditum(rid, media_release_audience="research",
                                                  media_release_authority="steward")
        summary = bridge.auditum_summary_for_index(archive)
        host.approve_auditum_media(summary["archive_sha256"], audience="research", receipt_ids=summary["head_ids"])
        host.put_auditum(archive, import_akousma=True, audience="research")
        other = host.put(base(uri=host.put_audio(data), content_hash=digest))
        before = host.record_sha256(rid), host.change_sequence()
        legacy_layout(host, empty_tables=empty_tables)
    for _ in range(2):
        with AkousmataStore(root) as upgraded:
            bindings = upgraded.conn.execute("SELECT * FROM auditum_materialized").fetchall()
            assert [tuple(row) for row in bindings] == [(rid, summary["genesis_id"], digest)]
            assert upgraded.canonical_media_allowed(other, digest)
            assert not upgraded.canonical_media_allowed(rid, digest)
            assert not upgraded.canonical_media_allowed(rid, digest, audience="public")
            assert upgraded.canonical_media_allowed(rid, digest, audience="research")
            with pytest.raises(ValueError, match="host-approved"):
                upgraded.export_record_as_auditum(rid, media_release_audience="public")
            assert (upgraded.record_sha256(rid), upgraded.change_sequence()) == before


@pytest.mark.parametrize("empty_tables", [False, True])
def test_upgrade_recovers_quarantined_overlay_proof(tmp_path, empty_tables):
    root = tmp_path / "legacy"
    with AkousmataStore(tmp_path / "source") as source, AkousmataStore(root) as legacy:
        item = base(uri="file:///quarantined-capture.wav")
        rid = source.put(item)
        overlay = source.append_overlay(rid, kind="summary_rename", payload={"summary": "retained title"})
        original = source.export_record_as_auditum(rid)
        summary = legacy.put_auditum(original, import_akousma=True)
        before = legacy.get(rid)
        assert "uri" not in before["audio"]
        sequence = legacy.change_sequence()
        legacy_layout(legacy, empty_tables=empty_tables)
    with AkousmataStore(root) as upgraded, AkousmataStore(tmp_path / "next") as destination:
        proof = upgraded.conn.execute("SELECT target_sha256 FROM overlay_target_history").fetchone()
        assert proof and proof[0] == overlay["target_record_sha256"]
        assert upgraded.change_sequence() == sequence
        assert upgraded.get(rid) == before
        assert upgraded.read_auditum_bytes(summary["genesis_id"]) == original
        for clear in (False, True):
            if clear:
                upgraded.conn.execute("DELETE FROM overlay_target_history")
                upgraded.conn.commit()
            restored = upgraded.export_record_as_auditum(rid)
            destination.put_auditum(restored, import_akousma=True)
            assert destination.get(rid) == before
            assert destination.list_overlays(rid) == [overlay]
            assert destination.effective_record(rid)["summary"] == "retained title"
        assert upgraded.conn.execute("SELECT count(*) FROM overlay_target_history").fetchone()[0] == 1
        assert not upgraded.conn.in_transaction


def test_upgrade_matching_another_snapshot_cannot_expand_scope(tmp_path):
    data = b"shared bytes"
    digest = hashlib.sha256(data).hexdigest()
    root = tmp_path / "legacy"
    with AkousmataStore(tmp_path / "source") as source, AkousmataStore(root) as host:
        rid = source.put(base(uri=source.put_audio(data), content_hash=digest))
        first = source.export_record_as_auditum(rid, media_release_audience="research")
        grant = bridge.auditum_summary_for_index(first)
        host.approve_auditum_media(grant["archive_sha256"], audience="research", receipt_ids=grant["head_ids"])
        host.put_auditum(first, import_akousma=True, audience="research")
        later = source.get(rid)
        later["provenance"]["rights_note"] = "changed"
        source.put(later)
        snapshot = host.put_auditum(source.export_record_as_auditum(rid))
        host.approve_auditum_media(snapshot["archive_sha256"], audience="owner_local", local_snapshot=True)
        legacy_layout(host, empty_tables=False)
    with AkousmataStore(root) as upgraded:
        assert upgraded.conn.execute("SELECT count(*) FROM auditum_materialized").fetchone()[0] == 2
        assert not upgraded.canonical_media_allowed(rid, digest)
        assert not upgraded.canonical_media_allowed(rid, digest, audience="public")


def test_feature_restore_requires_the_original_placeholder():
    raw = b"[0.237]"
    digest = hashlib.sha256(raw).hexdigest()
    name = f"features/sha256/{digest}.json"
    item = {"path": name, "json_path": ["capture", "seconds"], "sha256": digest}
    record = {"capture": {"seconds": 30}}
    with pytest.raises(ValueError, match="binding"):
        bridge._restore_offloaded_features(record, [item], {name: raw})
    assert record["capture"]["seconds"] == 30


def test_inline_audio_is_owner_only_and_requires_retained_embedded_audio(tmp_path):
    wav = io.BytesIO()
    with wave.open(wav, "wb") as output:
        output.setparams((1, 2, 16000, 0, "NONE", ""))
        output.writeframes(bytes(range(256)) * 3)
    data = wav.getvalue()
    digest = hashlib.sha256(data).hexdigest()
    encoded = base64.b64encode(data).decode()
    with AkousmataStore(tmp_path / "host") as host:
        record = base(uri=host.put_audio(data), content_hash=digest)
        record["created_at"] = "2020-01-01T00:00:00Z"
        record["extensions"]["capture"] = {
            "wav_base64": encoded, "audio_base64": encoded, "other": ["data:audio/wav;base64," + encoded],
            "private_notes": {"pcm_base64": "hidden-pcm"}, "raw_audio": [193731, 193732],
        }
        record["capture"] = {"direction": "live", "audio_bytes": [295961, 295962]}
        record["audio_base64"] = encoded
        record["extras"] = [{"name": "track", "key": "opus_base64", "value": "hidden-opus"},
                            {"attachment": encoded}, {"other": "DATA:AUDIO/ogg;base64,hidden-uri"}]
        rid = host.put(record)
        overlay = host.append_overlay(rid, kind="annotation", payload={
            "raw": [{"wav_base64": encoded, "audio_data": "hidden-audio", "flacBase64": "hidden-flac"}],
        })
        def assert_clean(path, owner=False):
            c = auditum.load_container(path)
            for name, payload in c.payloads.items():
                if owner and name.startswith("disclosures/"):
                    continue
                assert encoded.encode() not in payload and b"hidden-" not in payload
                assert b"193731" not in payload and b"295961" not in payload
                assert b"data:audio/" not in payload.lower()
        full = tmp_path / "full.auditum"
        host.export_record_as_auditum(rid, full)
        assert_clean(full, owner=True)
        assert bridge.auditum_to_akousma(full, verify_legacy_digest=True) == record
        assert bridge.auditum_extract_overlays(full) == [overlay]
        for i, opts in enumerate((
            {"include_audio": False}, {"media_status": "withheld"}, {"media_status": "ephemeral_local"},
            {"target_projection": "absent"}, {"target_projection": "redacted", "include_audio": False},
            {"target_projection": "thin", "external_resolvers": ["cas:sha256:" + digest]},
        )):
            out = tmp_path / f"filtered-{i}.auditum"
            host.export_record_as_auditum(rid, out, **opts)
            assert_clean(out)
        with pytest.raises(ValueError, match="inline audio"):
            host.export_record_as_auditum(rid, target_projection="thin", include_audio=False,
                                           external_resolvers=["data:audio/wav;base64," + encoded])
        grant = tmp_path / "grant"
        host.export_record_as_auditum(rid, grant, media_release_audience="research")
        assert_clean(grant)
        summary = host.put_auditum(grant)
        release_successor(grant, summary, revoked=True, at="2020-01-02T00:00:00Z")
        host.put_auditum(grant)
        assert host.media_revoked(rid, digest, audience="research")
        for projection in ("full", "absent", "redacted"):
            out = tmp_path / f"withdrawn-{projection}.auditum"
            host.export_record_as_auditum(rid, out, include_audio=False, target_projection=projection,
                                           media_release_audience="research")
            assert_clean(out)
        assert host.get(rid) == record and host.list_overlays(rid) == [overlay]


def test_redacted_overlay_proof_binds_the_exact_edit_and_canonical_base(tmp_path, monkeypatch):
    with AkousmataStore(tmp_path / "source") as source, AkousmataStore(tmp_path / "second") as second, \
            AkousmataStore(tmp_path / "third") as third, AkousmataStore(tmp_path / "fourth") as fourth:
        record = base(uri="file:///never-disclose-this.wav")
        rid = source.put(record)
        overlay = source.append_overlay(rid, kind="summary_rename", payload={"summary": "public edit"})
        second.put_auditum(source.export_record_as_auditum(rid), import_akousma=True)
        assert "uri" not in second.get(rid)["audio"]
        for i, (sender, recipient) in enumerate(((second, third), (third, fourth))):
            path = tmp_path / f"hop-{i}.auditum"
            sender.export_record_as_auditum(rid, path, target_projection="redacted", include_audio=False)
            c = auditum.load_container(path)
            layers, disclosures = bridge._extract_layers_and_disclosures(c)
            assert not disclosures and b"never-disclose-this" not in b"".join(c.payloads.values())
            profile = layers[c.manifest["genesis_id"]]["ext"][bridge.AUDITUM_AKOUSMA_PROFILE_ID]
            [binding] = profile["overlay_target_bindings"]
            assert len(binding) == 64 and bytes.fromhex(binding)
            recipient.put_auditum(path, import_akousma=True)
            assert recipient.get(rid) == second.get(rid)
            assert recipient.list_overlays(rid) == [overlay]
            assert recipient.effective_record(rid)["summary"] == "public edit"

        # Even a self-consistent overlay with a fresh ID cannot reuse the commitment.
        original = bridge._extract_overlays_from_layers
        def substitute(layers, disclosures):
            [changed] = original(layers, disclosures)
            changed.pop("overlay_id")
            changed["payload"]["summary"] = "substituted"
            changed["overlay_id"] = auditum.sha256_jcs(changed)
            return [changed]
        monkeypatch.setattr(bridge, "_extract_overlays_from_layers", substitute)
        with AkousmataStore(tmp_path / "unrelated") as other:
            with pytest.raises(ValueError, match="overlay identity or target"):
                other.put_auditum(path, import_akousma=True)
            assert not other.get(rid) and not other.list_auditums()
