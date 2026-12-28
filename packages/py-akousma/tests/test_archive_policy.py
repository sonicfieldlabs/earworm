"""Cross-version identity, disclosure policy and durable archive lifecycle."""
import hashlib
import json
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
        bridge.akousma_to_auditum(r, output_path=out, target_projection=projection,
                                  strip_audiences=["other"], external_resolvers=["cas:sha256:" + "a"*64])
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
