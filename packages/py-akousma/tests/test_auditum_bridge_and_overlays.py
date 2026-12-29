"""Tests for org.sonicfieldlabs.akousma/1 bridge, append-only overlays, and external .auditum indexing."""

from __future__ import annotations

import hashlib
import io
import json
import math
import struct
import wave
import zipfile
from copy import deepcopy
from pathlib import Path

import akousma
import auditum
import pytest
from akousma.auditum_bridge import (
    AUDITUM_AKOUSMA_PROFILE_ID,
    akousma_to_auditum,
    auditum_extract_overlays,
    auditum_summary_for_index,
    auditum_to_akousma,
    canonical_legacy_sha256,
    validate_auditum_akousma_profile,
)
from akousma.store import OVERLAY_CONTRACT, OVERLAY_KINDS, AkousmataStore

EARWORM_ROOT = Path(__file__).resolve().parents[3]
PY_AKOUSMA_ROOT = Path(__file__).resolve().parents[1]
AUDITUM_VECTORS_DIR = EARWORM_ROOT.parent / "auditum-record" / "conformance" / "vectors"


def _make_wav_bytes(sample_rate: int = 16000, samples: int = 160, freq: float = 440.0) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(samples):
            val = int(10000 * math.sin(2.0 * math.pi * freq * i / sample_rate))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _load_earworm_fixture(rel: str) -> dict:
    return json.loads((EARWORM_ROOT / rel).read_text(encoding="utf-8"))


def test_profile_schema_mirror_and_vendored_wheel_sha256() -> None:
    core_schema = (EARWORM_ROOT / "packages/core/schemas/auditum-akousma-profile.schema.json").read_bytes()
    py_schema = (Path(akousma.__file__).parent / "auditum-akousma-profile.schema.json").read_bytes()
    assert core_schema == py_schema

    sums_path = PY_AKOUSMA_ROOT / "vendor" / "SHA256SUMS"
    assert sums_path.is_file()
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected_hex, rel_wheel = line.split(None, 1)
        wheel_path = PY_AKOUSMA_ROOT / rel_wheel.strip()
        assert wheel_path.is_file()
        actual_hex = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
        assert actual_hex == expected_hex


def test_audio_bearing_roundtrip_with_embedded_aligned_wav(tmp_path: Path) -> None:
    wav = _make_wav_bytes()
    wav_sha = hashlib.sha256(wav).hexdigest()
    with AkousmataStore(tmp_path / "store") as store:
        uri = store.put_audio(wav, ext="wav")
        rec = akousma.new_akousma(
            audio={
                "asset_id": "asset_roundtrip_1",
                "uri": uri,
                "content_hash": f"sha256:{wav_sha}",
                "duration_seconds": 0.01,
                "sample_rate": 16000,
                "channels": 1,
            },
            originating_app="oida",
            source_type="recorded",
            origin="live-input",
            summary="Test tone recording",
            tags=["tone", "roundtrip"],
            listening={"oida.signal": {"summary": "pure 440Hz sine", "payload": {"rms_dbfs": -12.4}}},
        )
        store.put(rec)

        out_path = tmp_path / "roundtrip.auditum"
        akousma_to_auditum(rec, store=store, output_path=out_path, target_projection="full")
        rep = auditum.verify(out_path)
        assert rep.ok, rep.errors

        # Embedded WAV is 64-byte aligned and byte-identical via zero-copy slice
        sl = auditum.locate_media_slice(out_path, wav_sha)
        assert sl is not None and sl.aligned_64 is True
        assert out_path.read_bytes()[sl.data_start : sl.data_end] == wav

        reconstructed = auditum_to_akousma(out_path, verify_legacy_digest=True)
        assert reconstructed == rec
        assert akousma.validation_errors(reconstructed) == []


@pytest.mark.parametrize(
    "fixture_rel,projection",
    [
        ("tests/fixtures/oida-capture-refusal.akousma.json", "absent"),
        ("tests/fixtures/human-listening-only.akousma.json", "absent"),
        ("tests/fixtures/oida-accountable-listen.akousma.json", "full"),
        ("tests/fixtures/oida-covenant-listen.akousma.json", "full"),
        ("tests/contracts/representations/record-19.json", "absent"),
    ],
)
def test_canonical_earworm_fixtures_roundtrip_losslessly(fixture_rel: str, projection: str, tmp_path: Path) -> None:
    rec = _load_earworm_fixture(fixture_rel)
    out = tmp_path / (Path(fixture_rel).stem + ".auditum")
    ctx = {"allow_unverified_external_policy": True} if projection != "full" and rec.get("covenant") else None
    akousma_to_auditum(rec, output_path=out, target_projection=projection, export_context=ctx)
    rep = auditum.verify(out)
    assert rep.ok, f"{fixture_rel}: {rep.errors}"

    reconstructed = auditum_to_akousma(out, verify_legacy_digest=True)
    assert reconstructed == rec


def test_covenant_prose_forbidden_and_markdown_prose_suppressed(tmp_path: Path) -> None:
    rec = _load_earworm_fixture("tests/fixtures/oida-covenant-listen.akousma.json")
    out = tmp_path / "covenant.auditum"
    akousma_to_auditum(rec, output_path=out, target_projection="full")
    cont = auditum.load_container(out)

    # Confirm governance policy_ref enforces content_included=False and no prose leakage
    policy_layers = [
        json.loads(raw)
        for p, raw in cont.payloads.items()
        if p.startswith("layers/") and json.loads(raw).get("subtype") == "policy_ref"
    ]
    assert len(policy_layers) == 1
    assert policy_layers[0]["content_included"] is False
    assert "no-untyped-prose" in policy_layers[0]["rules_applied"]

    md = cont.payloads["AUDITUM.md"].decode("utf-8")
    assert "Prose: suppressed" in md
    assert "Two people talk near moving water" not in md

    # Direct profile validation rejects raw covenant prose
    bad_profile = {
        "profile": AUDITUM_AKOUSMA_PROFILE_ID,
        "akousma_id": "akm_bad_cov",
        "schema_version": "1.6.0",
        "provenance": {"source_type": "recorded", "origin": "file", "originating_app": "oida"},
        "lineage": {"parent_akousma_ids": []},
        "covenant": {
            "id": "river/1",
            "content_included": False,
            "prose": "forbidden verbatim covenant text",
        },
    }
    assert validate_auditum_akousma_profile(bad_profile)


def test_location_and_private_answers_redacted_preserving_ancestor_hashes(tmp_path: Path) -> None:
    wav = _make_wav_bytes()
    wav_sha = hashlib.sha256(wav).hexdigest()
    with AkousmataStore(tmp_path / "store") as store:
        uri = store.put_audio(wav, ext="wav")
        rec = akousma.new_akousma(
            audio={"asset_id": "a_priv", "uri": uri, "content_hash": f"sha256:{wav_sha}"},
            originating_app="oida",
            location=akousma.location(6.31415, -76.12345, label="Secret Nest Ridge", source="gps"),
            summary="Cloud forest encounter",
        )
        rec["annotations"]["_private_answers"] = {"observer_name": "Private Human Name"}

        full_path = tmp_path / "full.auditum"
        red_path = tmp_path / "redacted.auditum"

        akousma_to_auditum(
            rec,
            store=store,
            output_path=full_path,
            target_projection="full",
            media_release_audience="public",
            media_release_authority="stewardship-board",
        )
        akousma_to_auditum(
            rec,
            store=store,
            output_path=red_path,
            target_projection="redacted",
            strip_audiences=["owner_local"],
            authority="stewardship-board",
            media_release_audience="public",
            media_release_authority="stewardship-board",
        )

        assert auditum.verify(full_path).ok
        assert auditum.verify(red_path).ok

        # Full restores exact location and _private_answers
        full_rec = auditum_to_akousma(full_path, verify_legacy_digest=True)
        assert full_rec["location"]["lat"] == 6.31415
        assert full_rec["annotations"]["_private_answers"]["observer_name"] == "Private Human Name"

        # Redacted strips location and _private_answers without mutating ancestor layer hashes!
        diff = auditum.diff_records(full_path, red_path)
        assert diff["same_genesis"] is True
        assert diff["layers_only_in_a"] == []
        assert len(diff["shared_layers"]) >= 2
        assert len(diff["layers_only_in_b"]) == 1  # projection_receipt
        assert len(diff["disclosures_removed_in_b"]) == 3  # location, private_entries, audio.uri

        red_cont = auditum.load_container(red_path)
        for rel, raw in red_cont.payloads.items():
            text = raw.decode("utf-8", errors="ignore")
            assert "6.31415" not in text, f"GPS leaked into {rel}"
            assert "Secret Nest Ridge" not in text, f"Location label leaked into {rel}"
            assert "Private Human Name" not in text, f"Private answer leaked into {rel}"

        red_rec = auditum_to_akousma(red_path)
        assert "location" not in red_rec
        assert "_private_answers" not in red_rec.get("annotations", {})


def test_heavy_dsp_feature_offloading_and_lossless_rehydration(tmp_path: Path) -> None:
    # Build >24 KiB similarityVector inside listening namespace
    big_vec = [round(math.sin(i * 0.01), 6) for i in range(3000)]
    rec = akousma.new_akousma(
        audio={"asset_id": "a_dsp", "duration_seconds": 5.0},
        originating_app="oida",
        listening={
            "oida.spectral": {
                "summary": "Dense spectral embedding",
                "payload": {"similarityVector": big_vec, "centroid_hz": 1820.5},
            }
        },
    )
    out = tmp_path / "dsp.auditum"
    akousma_to_auditum(rec, output_path=out, target_projection="full", offload_features=True)
    assert auditum.verify(out).ok

    cont = auditum.load_container(out)
    feature_paths = [p for p in cont.payloads if p.startswith("features/sha256/")]
    assert len(feature_paths) == 1

    # Confirm genesis layer stayed tiny (offloaded vector is NOT inline in layer JSON)
    genesis_hex = cont.manifest["genesis_id"].removeprefix("sha256:")
    genesis_raw = cont.payloads[f"layers/sha256/{genesis_hex}.json"]
    assert len(genesis_raw) < 8192

    # Re-hydration restores exact original record and legacy SHA-256!
    reconstructed = auditum_to_akousma(out, verify_legacy_digest=True)
    assert reconstructed == rec
    assert reconstructed["listening"]["oida.spectral"]["payload"]["similarityVector"] == big_vec


def test_five_state_media_modes(tmp_path: Path) -> None:
    wav = _make_wav_bytes()
    wav_sha = hashlib.sha256(wav).hexdigest()
    rec = akousma.new_akousma(
        audio={"asset_id": "a_states", "content_hash": f"sha256:{wav_sha}", "duration_seconds": 0.01},
        originating_app="oida",
    )

    # thin / external
    thin_bytes = akousma_to_auditum(
        rec,
        target_projection="thin",
        external_resolvers=[f"https://archive.example.org/media/{wav_sha}.wav"],
    )
    thin_sum = auditum_summary_for_index(thin_bytes)
    assert thin_sum["projection"] == "thin"
    assert thin_sum["media"][0]["status"] == "external"

    # ephemeral_local (no bytes embedded, no path, no resolvers)
    eph_bytes = akousma_to_auditum(rec, target_projection="full", media_status="ephemeral_local")
    eph_sum = auditum_summary_for_index(eph_bytes)
    assert eph_sum["media"][0]["status"] == "ephemeral_local"
    assert "path" not in eph_sum["media"][0]
    assert "resolvers" not in eph_sum["media"][0]


def test_external_tier0_conformance_vectors_indexing_and_non_resurrection(tmp_path: Path) -> None:
    if not AUDITUM_VECTORS_DIR.is_dir():
        pytest.skip("Sibling auditum-record/conformance/vectors not present")

    pos_files = sorted(AUDITUM_VECTORS_DIR.glob("pos-0[1-8]-*.auditum"))
    assert len(pos_files) == 8

    with AkousmataStore(tmp_path / "store") as store:
        indexed_ids: dict[str, str] = {}
        for fpath in pos_files:
            summary = store.put_auditum(fpath, verify_signatures=False)
            assert summary["is_sfl_akousma"] is False
            assert summary["akousma_id"] is None
            assert store.get_auditum(summary["genesis_id"]) is not None
            assert store.read_auditum_bytes(summary["genesis_id"]) == fpath.read_bytes()
            indexed_ids[fpath.name] = summary["genesis_id"]

        all_items = store.list_auditums(limit=50)
        assert len(all_items) == 8

        bio_items = store.list_auditums(profile="org.birdnet.bioacoustics/1")
        assert len(bio_items) == 1
        assert bio_items[0]["has_disputes"] is True

        # External Tier 0 record cannot be decoded as SFL akousma
        with pytest.raises(ValueError, match="org.sonicfieldlabs.akousma/1"):
            auditum_to_akousma(pos_files[0])

        # Forgetting an external .auditum blocks silent resurrection
        pos01_gid = indexed_ids["pos-01-minimal-tier0-bare.auditum"]
        receipt = store.forget_auditum(pos01_gid, actor="steward", reason="test forget")
        assert receipt is not None
        assert store.get_auditum(pos01_gid) is None
        with pytest.raises(ValueError, match="forgetting receipt"):
            store.put_auditum(AUDITUM_VECTORS_DIR / "pos-01-minimal-tier0-bare.auditum")

        # Forgetting an SFL akousma blocks put_auditum() resurrection of an exported .auditum
        rec = akousma.new_akousma(audio={"asset_id": "a_fgt"}, originating_app="oida", summary="Forget me")
        store.put(rec)
        exported = store.export_record_as_auditum(rec["akousma_id"])
        assert store.forget_with_receipt(rec["akousma_id"], actor="owner", reason="consent withdrawn") is not None
        with pytest.raises(ValueError, match="forgotten akousma"):
            store.put_auditum(exported)


def test_rule7_append_only_overlays_never_mutate_stored_record_sha256(tmp_path: Path) -> None:
    with AkousmataStore(tmp_path / "store") as store:
        base = akousma.new_akousma(
            audio={"asset_id": "a_imm", "duration_seconds": 4.0},
            originating_app="oida",
            summary="Original immutable summary",
            tags=["initial"],
        )
        rid = store.put(base)
        orig_json_row = store.conn.execute("SELECT record FROM akousmata WHERE akousma_id=?", (rid,)).fetchone()["record"]
        orig_sha = store.record_sha256(rid)
        assert orig_sha == canonical_legacy_sha256(base)

        ov1 = store.append_overlay(
            rid,
            kind="summary_rename",
            payload={"summary": "Curated display summary", "tags": ["curated"]},
            actor="curator-1",
            reason="Clarified location label",
            created_at="2026-12-28T01:00:00Z",
        )
        assert ov1["contract"] == OVERLAY_CONTRACT
        assert ov1["overlay_id"].startswith("sha256:")
        assert ov1["target_record_sha256"] == orig_sha
        assert ov1["parent_overlay_ids"] == []

        ov2 = store.append_overlay(
            rid,
            kind="evaluation",
            payload={"score": 0.91, "judge": "algophony-v2"},
            actor="algophony",
            created_at="2026-12-28T01:01:00Z",
        )
        assert ov2["parent_overlay_ids"] == [ov1["overlay_id"]]

        ov3 = store.append_overlay(
            rid,
            kind="relation",
            payload={"relation": akousma.relation("compares_with", "akm_OTHER0001", "benchmark pair")},
            actor="algophony",
            created_at="2026-12-28T01:02:00Z",
        )
        ov4 = store.append_overlay(
            rid,
            kind="annotation",
            payload={"key": "editorial_flag", "value": "featured"},
            actor="curator-1",
            created_at="2026-12-28T01:03:00Z",
        )
        ov5 = store.append_overlay(
            rid,
            kind="lineage_attestation",
            payload={"attested_parent": "akm_PARENT001", "basis": "confirmed"},
            actor="khipu",
            created_at="2026-12-28T01:04:00Z",
        )
        ov6 = store.append_overlay(
            rid,
            kind="relisten",
            payload={"note": "Second pass noticed background chime"},
            actor="human-1",
            created_at="2026-12-28T01:05:00Z",
        )
        assert len(store.list_overlays(rid)) == 6
        assert len(store.list_overlays(rid, kind="evaluation")) == 1
        assert set(OVERLAY_KINDS) == {o["kind"] for o in store.list_overlays(rid)}

        # Rule 7 PROOF: underlying akousmata.record row & SHA-256 NEVER changed!
        after_json_row = store.conn.execute("SELECT record FROM akousmata WHERE akousma_id=?", (rid,)).fetchone()["record"]
        assert after_json_row == orig_json_row
        assert store.record_sha256(rid) == orig_sha
        assert store.get(rid) == base
        assert store.get(rid)["summary"] == "Original immutable summary"

        # Effective record folds all overlays non-destructively and remains schema-valid
        eff = store.effective_record(rid)
        assert eff is not None
        assert akousma.validation_errors(eff) == []
        assert eff["summary"] == "Curated display summary"
        assert "curated" in eff["tags"]
        assert eff["extensions"]["algophony.eval"]["score"] == 0.91
        assert any(r["target_akousma_id"] == "akm_OTHER0001" for r in eff["lineage"]["relations"])
        assert eff["annotations"]["editorial_flag"] == "featured"
        assert eff["extensions"]["lineage_attestations"][0]["supersedes_owner_record"] is False
        assert len(eff["extensions"]["relisten_overlays"]) == 1

        # Exporting to .auditum preserves untouched genesis + appends 6 overlay annotation layers
        archive_bytes = store.export_record_as_auditum(rid)
        summary = store.put_auditum(archive_bytes)
        assert summary["is_sfl_akousma"] is True
        assert summary["akousma_id"] == rid
        assert summary["layer_count"] == 7  # 1 genesis encounter + 6 overlay annotations

        # Base record reconstructed from archive still matches original immutable SHA-256
        reconstructed = auditum_to_akousma(archive_bytes, verify_legacy_digest=True)
        assert reconstructed == base

        # Forgetting removes overlays and blocks further overlays
        store.forget_with_receipt(rid, actor="owner", reason="withdraw")
        assert store.list_overlays(rid) == []
        with pytest.raises(ValueError, match="forgetting receipt"):
            store.append_overlay(rid, kind="summary_rename", payload={"summary": "nope"})


def test_sensitive_overlay_fields_merkle_isolated_and_stripped_on_redacted_and_absent(tmp_path: Path) -> None:
    sentinels = (
        "PATCHED-GPS-SENTINEL",
        "6.25",
        "-75.59",
        "PRIVATE-SENTINEL",
        "HIDDEN-PROFILE",
        "HIDDEN-HUMAN",
    )
    with AkousmataStore(tmp_path / "store") as store:
        # Base record with no audio.uri, no location, and no private answers so the ONLY
        # disclosures in the archive originate from the overlays!
        base = akousma.new_akousma(
            audio={"asset_id": "asset_overlay_privacy"},
            originating_app="akousmata",
            summary="Base summary without location or private notes",
            tags=["field"],
        )
        rid = store.put(base)

        ov_direct = store.append_overlay(
            rid,
            kind="annotation",
            payload={
                "location_set": {"lat": 6.25, "lon": -75.59, "label": "PATCHED-GPS-SENTINEL"},
                "_private_answers": {"secret": "PRIVATE-SENTINEL"},
                "public_flag": "kept-direct",
            },
            actor="curator-1",
            created_at="2026-12-28T02:00:00Z",
        )
        ov_curation = store.append_overlay(
            rid,
            kind="annotation",
            payload={
                "akousmata_curation": {
                    "summary_set": "Curated display summary",
                    "location_set": {"lat": 6.25, "lon": -75.59, "label": "PATCHED-GPS-SENTINEL"},
                    "annotations_patch": {
                        "_private_answers": {"secret": "PRIVATE-SENTINEL"},
                        "private_profile": {"name": "HIDDEN-PROFILE"},
                        "public_note": "visible-note",
                    },
                }
            },
            actor="curator-1",
            created_at="2026-12-28T02:01:00Z",
        )
        ov_kv = store.append_overlay(
            rid,
            kind="annotation",
            payload={
                "key": "human_profile",
                "value": {"handle": "HIDDEN-HUMAN"},
            },
            actor="curator-1",
            created_at="2026-12-28T02:02:00Z",
        )

        full_path = tmp_path / "overlay-full.auditum"
        red_path = tmp_path / "overlay-redacted.auditum"
        abs_path = tmp_path / "overlay-absent.auditum"

        store.export_record_as_auditum(rid, output_path=full_path, target_projection="full")
        store.export_record_as_auditum(
            rid,
            output_path=red_path,
            target_projection="redacted",
            authority="stewardship-board",
        )
        store.export_record_as_auditum(
            rid,
            output_path=abs_path,
            target_projection="absent",
            authority="stewardship-board",
        )

        assert auditum.verify(full_path).ok
        assert auditum.verify(red_path).ok
        assert auditum.verify(abs_path).ok

        # 1. FULL export: sensitive overlay values exist ONLY under disclosures/, NEVER in layers/ or AUDITUM.md
        full_cont = auditum.load_container(full_path)
        disc_texts: list[str] = []
        disc_objs: list[dict] = []
        for rel, raw in full_cont.payloads.items():
            text = raw.decode("utf-8", errors="ignore")
            if rel.startswith("disclosures/"):
                disc_texts.append(text)
                disc_objs.append(json.loads(text))
            else:
                for token in sentinels:
                    assert token not in text, f"Sensitive overlay token {token!r} leaked into {rel}"

        assert len(disc_objs) == 5  # ov_direct(2) + ov_curation(2) + ov_kv(1)
        assert all(d["audience"] == "owner_local" for d in disc_objs)
        assert {d["category"] for d in disc_objs} == {"location", "private_note"}
        joined_discs = "\n".join(disc_texts)
        for token in sentinels:
            assert token in joined_discs, f"Expected {token!r} in disclosures/"

        # Full rehydration recovers base record losslessly AND overlay payloads cleanly
        assert auditum_to_akousma(full_path, verify_legacy_digest=True) == base
        rehydrated_overlays = auditum_extract_overlays(full_path)
        assert [ov["overlay_id"] for ov in rehydrated_overlays] == [
            ov_direct["overlay_id"],
            ov_curation["overlay_id"],
            ov_kv["overlay_id"],
        ]
        assert rehydrated_overlays[0]["payload"] == ov_direct["payload"]
        assert rehydrated_overlays[1]["payload"] == ov_curation["payload"]
        assert rehydrated_overlays[2]["payload"] == ov_kv["payload"]

        full_effective = auditum_to_akousma(full_path, verify_legacy_digest=True, apply_overlays=True)
        assert full_effective["summary"] == "Curated display summary"
        assert full_effective["location"]["label"] == "PATCHED-GPS-SENTINEL"
        assert full_effective["location"]["lat"] == 6.25
        assert full_effective["annotations"]["_private_answers"]["secret"] == "PRIVATE-SENTINEL"
        assert full_effective["annotations"]["human_profile"]["handle"] == "HIDDEN-HUMAN"

        # 2. REDACTED export: zero occurrences of sensitive tokens anywhere, ancestor layer hashes intact
        diff = auditum.diff_records(full_path, red_path)
        assert diff["same_genesis"] is True
        assert diff["layers_only_in_a"] == []
        assert len(diff["layers_only_in_b"]) == 1  # projection_receipt
        assert len(diff["disclosures_removed_in_b"]) == 5

        red_cont = auditum.load_container(red_path)
        assert not any(p.startswith("disclosures/") for p in red_cont.payloads)
        for rel, raw in red_cont.payloads.items():
            text = raw.decode("utf-8", errors="ignore")
            for token in sentinels:
                assert token not in text, f"Sensitive overlay token {token!r} leaked into redacted {rel}"
        with zipfile.ZipFile(red_path, "r") as zf:
            for name in zf.namelist():
                entry_text = zf.read(name).decode("utf-8", errors="ignore")
                for token in sentinels:
                    assert token not in entry_text, f"Sensitive overlay token {token!r} leaked into redacted ZIP {name}"
        raw_red_bytes = red_path.read_bytes()
        for token in sentinels:
            assert token.encode("utf-8") not in raw_red_bytes
        raw_red_manifest = json.dumps(red_cont.manifest)
        for token in sentinels:
            assert token not in raw_red_manifest

        red_effective = auditum_to_akousma(red_path, apply_overlays=True)
        assert red_effective["summary"] == "Curated display summary"
        assert red_effective["annotations"]["public_note"] == "visible-note"
        assert "location" not in red_effective
        assert "_private_answers" not in red_effective.get("annotations", {})
        assert "private_profile" not in red_effective.get("annotations", {})
        assert "human_profile" not in red_effective.get("annotations", {})
        assert "key" not in red_effective.get("annotations", {})

        # 3. ABSENT export: zero disclosures, zero occurrences of sensitive tokens anywhere
        abs_cont = auditum.load_container(abs_path)
        assert abs_cont.manifest["projection"] == "absent"
        assert not any(p.startswith("disclosures/") for p in abs_cont.payloads)
        for rel, raw in abs_cont.payloads.items():
            text = raw.decode("utf-8", errors="ignore")
            for token in sentinels:
                assert token not in text, f"Sensitive overlay token {token!r} leaked into absent {rel}"
        with zipfile.ZipFile(abs_path, "r") as zf:
            for name in zf.namelist():
                entry_text = zf.read(name).decode("utf-8", errors="ignore")
                for token in sentinels:
                    assert token not in entry_text, f"Sensitive overlay token {token!r} leaked into absent ZIP {name}"
        raw_abs_bytes = abs_path.read_bytes()
        for token in sentinels:
            assert token.encode("utf-8") not in raw_abs_bytes

        # 4. Audio-less listening-only record with sensitive overlay exported directly to absent
        listening_only = _load_earworm_fixture("tests/fixtures/human-listening-only.akousma.json")
        lo_id = store.put(listening_only)
        store.append_overlay(
            lo_id,
            kind="annotation",
            payload={
                "location_set": {"lat": 6.25, "lon": -75.59, "label": "PATCHED-GPS-SENTINEL"},
                "_private_answers": {"secret": "PRIVATE-SENTINEL"},
            },
            actor="curator-1",
            created_at="2026-12-28T02:05:00Z",
        )
        lo_abs = tmp_path / "listening-only-absent.auditum"
        store.export_record_as_auditum(
            lo_id,
            output_path=lo_abs,
            target_projection="absent",
            authority="stewardship-board",
        )
        assert auditum.verify(lo_abs).ok
        lo_cont = auditum.load_container(lo_abs)
        assert lo_cont.manifest["projection"] == "absent"
        assert not any(p.startswith("disclosures/") for p in lo_cont.payloads)
        for rel, raw in lo_cont.payloads.items():
            text = raw.decode("utf-8", errors="ignore")
            for token in sentinels:
                assert token not in text, f"Sensitive overlay token {token!r} leaked into listening-only absent {rel}"


def test_effective_record_topological_causal_ordering_same_second(tmp_path: Path) -> None:
    same_ts = "2026-12-28T06:00:00Z"
    with AkousmataStore(tmp_path / "store") as store:
        # Exercise enough candidate child suffixes to guarantee at least one pair where
        # child.overlay_id < parent.overlay_id lexically despite identical created_at!
        saw_reverse_lexical = False
        saw_forward_lexical = False
        for idx in range(16):
            rec = akousma.new_akousma(
                audio={"asset_id": f"asset_causal_{idx}"},
                originating_app="akousmata",
                summary=f"Original {idx}",
            )
            rid = store.put(rec)
            parent = store.append_overlay(
                rid,
                kind="summary_rename",
                payload={"summary": f"Parent summary {idx}"},
                actor="curator-1",
                created_at=same_ts,
            )
            child = store.append_overlay(
                rid,
                kind="summary_rename",
                payload={"summary": f"Child wins {idx}"},
                actor="curator-1",
                parent_overlay_ids=[parent["overlay_id"]],
                created_at=same_ts,
            )
            if child["overlay_id"] < parent["overlay_id"]:
                saw_reverse_lexical = True
            else:
                saw_forward_lexical = True

            eff = store.effective_record(rid)
            assert eff is not None
            assert eff["summary"] == f"Child wins {idx}"

            exported_path = tmp_path / f"causal_{idx}.auditum"
            store.export_record_as_auditum(rid, output_path=exported_path)
            assert auditum.verify(exported_path).ok
            ovs = auditum_extract_overlays(exported_path)
            assert [o["overlay_id"] for o in ovs] == [parent["overlay_id"], child["overlay_id"]]
            assert auditum_to_akousma(exported_path, apply_overlays=True)["summary"] == f"Child wins {idx}"

        assert saw_reverse_lexical and saw_forward_lexical
