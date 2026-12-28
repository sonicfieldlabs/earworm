"""Regression tests for Auditum v1.0-draft2 embeddings, model-native fields, and sub-clip overlays."""

from __future__ import annotations

import hashlib
import math
import struct
import wave
from pathlib import Path

import pytest

import auditum
from akousma import AkousmataStore, new_akousma
from akousma.auditum_bridge import akousma_to_auditum, auditum_to_akousma, canonical_legacy_sha256

_CLAP_SPACE = {
    "model": "laion/larger_clap_general",
    "revision": "ada0c23a36c4e8582805bb38fec3905903f18b41",
    "preprocessing_sha256": "45c177e763967b5846c3335cde454610919ebe36de26740800d7541502ca4058",
    "dimensions": 4,
    "pooling": "projected L2",
    "metric": "cosine",
}


def test_standard_f32_embedding_and_model_native_metadata_roundtrip(tmp_path: Path) -> None:
    store = AkousmataStore(tmp_path / "store")
    rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={
            "asset_id": "asset_clap_1",
            "content_hash": "c" * 64,
            "duration_seconds": 1.5,
            "sample_rate": 48000,
            "channels": 1,
        },
        listening={
            "clap.local": {
                "summary": "Real CLAP embedding + model-native provenance",
                "payload": {
                    "listening_mode": "signal-inspection",
                    "context_policy": "independent",
                    "orientation_sha256": "a" * 64,
                    "apparatus": {
                        "provider_id": "local",
                        "model_id": "laion/larger_clap_general",
                        "requested_model_id": "laion/larger_clap_general",
                        "deployment_id": "clap-local",
                        "revision": _CLAP_SPACE["revision"],
                        "runtime_backend": "cpu",
                    },
                    "input_rendition": {
                        "submitted_sha256": "b" * 64,
                        "representation_form": "waveform",
                        "sample_rate_hz": 48000,
                        "channels": 1,
                        "start_ms": 0,
                        "end_ms": 1500,
                        "encoding": "mono-f32le",
                        "transformations": ["mono_mixdown"],
                        "binding_basis": "verified",
                    },
                    "telemetry": {"status": "complete", "latency_ms": 95.0, "cost_usd": 0.0},
                    "embedding": {"space": _CLAP_SPACE, "vector": [0.5, 0.5, 0.5, 0.5]},
                },
            }
        },
        tags=["clap"],
    )
    store.put(rec)
    out = tmp_path / "rec.auditum"
    akousma_to_auditum(rec, store=store, output_path=out, target_projection="full", include_audio=False)

    # 1. Verified standardized float32 embedding is directly extractable by any Core Auditum reader
    extracted = auditum.extract_embeddings(out)
    assert len(extracted) == 1
    assert extracted[0].space["model"] == "laion/larger_clap_general"
    assert extracted[0].path.endswith(".f32")
    assert pytest.approx(auditum.compare_embeddings(extracted[0], extracted[0]), rel=1e-5) == 1.0

    # 2. Model-native observation fields are populated in the immutable Core observation layer
    container = auditum.load_container(out)
    obs_layers = [
        l for p, raw in container.payloads.items()
        if p.startswith("layers/sha256/")
        for l in [auditum.parse_json_strict(raw)]
        if l.get("kind") == "observation"
    ]
    assert len(obs_layers) == 1
    obs = obs_layers[0]
    assert obs["listening_mode"] == "signal-inspection"
    assert obs["context_policy"] == "independent"
    assert obs["orientation_sha256"] == "a" * 64
    assert obs["apparatus"]["model_id"] == "laion/larger_clap_general"
    assert obs["input_rendition"]["representation_form"] == "waveform"
    assert obs["telemetry"]["status"] == "complete"

    # 3. Canonical restoration remains 100% bit-exact (Rule 7 legacy SHA-256 unchanged!)
    restored = auditum_to_akousma(out)
    restored_rec = restored["akousma"] if "akousma" in restored else restored
    assert canonical_legacy_sha256(restored_rec) == canonical_legacy_sha256(rec)

    # 4. Non-local redacted export strips unapproved float32 embeddings fail-closed
    redacted = tmp_path / "rec-redacted.auditum"
    akousma_to_auditum(
        rec,
        store=store,
        output_path=redacted,
        target_projection="redacted",
        include_audio=False,
        local_only=False,
    )
    assert auditum.extract_embeddings(redacted) == []


def test_subclip_overlay_relation_propagates_to_core_annotation(tmp_path: Path) -> None:
    store = AkousmataStore(tmp_path / "store")
    rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "asset_rel_1", "content_hash": "d" * 64, "duration_seconds": 1.0},
        tags=["source"],
    )
    store.put(rec)
    target_gid = f"sha256:{'e' * 64}"
    target_lid = f"sha256:{'f' * 64}"
    overlay = {
        "overlay_id": "ov_rel_subclip_1",
        "kind": "relation",
        "created_at": "2026-12-28T14:10:00Z",
        "target_akousma_id": rec["akousma_id"],
        "target_record_sha256": canonical_legacy_sha256(rec),
        "parent_overlay_ids": [],
        "actor": "curator",
        "payload": {
            "type": "answers",
            "target_akousma_id": "akm_01TARGET0000000000000000",
            "target_genesis_id": target_gid,
            "target_layer_id": target_lid,
            "source_time_range_ms": [100, 900],
            "target_time_range_ms": [200, 800],
        },
    }
    out = tmp_path / "rel.auditum"
    akousma_to_auditum(
        rec,
        store=store,
        output_path=out,
        target_projection="full",
        include_audio=False,
        overlays=[overlay],
    )
    container = auditum.load_container(out)
    ann_layers = [
        l for p, raw in container.payloads.items()
        if p.startswith("layers/sha256/")
        for l in [auditum.parse_json_strict(raw)]
        if l.get("kind") == "annotation"
    ]
    assert len(ann_layers) == 1
    rel = ann_layers[0]["relations"][0]
    assert rel["target_genesis_id"] == target_gid
    assert rel["target_layer_id"] == target_lid
    assert rel["source_time_range_ms"] == [100.0, 900.0]
    assert rel["target_time_range_ms"] == [200.0, 800.0]


def _make_52_byte_wav() -> bytes:
    """Build a valid 52-byte PCM WAV (44-byte header + 8 bytes of samples)."""
    pcm = struct.pack("<4h", 0, 1000, -1000, 0)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        32000,
        2,
        16,
        b"data",
        len(pcm),
    )
    wav = header + pcm
    assert len(wav) == 52
    return wav


def test_inline_52_byte_wav_and_private_namespaces_excluded_from_observations(tmp_path: Path) -> None:
    import base64
    from akousma import auditum_bridge as bridge

    wav52 = _make_52_byte_wav()
    wav52_b64 = base64.b64encode(wav52).decode("ascii")
    assert bridge.has_inline_audio_payload(wav52_b64)

    store = AkousmataStore(tmp_path / "store")
    rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "asset_inline_1", "content_hash": "1" * 64, "duration_seconds": 1.0},
        listening={
            "clap.local": {
                "summary": "Public listening with inline audio in metadata fields",
                "payload": {
                    "listening_mode": wav52_b64,
                    "apparatus": {
                        "provider_id": "local",
                        "model_id": wav52_b64,
                        "runtime_backend": "cpu",
                    },
                    "input_rendition": {
                        "representation_form": "waveform",
                        "encoding": wav52_b64,
                        "sample_rate_hz": 16000,
                        "channels": 1,
                        "transformations": ["mono_mixdown", wav52_b64],
                    },
                    "embedding": {
                        "space": {**_CLAP_SPACE, "model": wav52_b64},
                        "vector": [0.5, 0.5, 0.5, 0.5],
                    },
                },
            },
            "_private": {
                "summary": "Private listening namespace",
                "payload": {
                    "listening_mode": "secret-private-mode",
                    "apparatus": {"model_id": "secret-private-model"},
                    "embedding": {"space": _CLAP_SPACE, "vector": [1.0, 0.0, 0.0, 0.0]},
                },
            },
            "restricted.ns": {
                "visibility": "private",
                "payload": {
                    "listening_mode": "restricted-ns-mode",
                    "apparatus": {"model_id": "restricted-ns-model"},
                    "embedding": {"space": _CLAP_SPACE, "vector": [0.0, 1.0, 0.0, 0.0]},
                },
            },
        },
    )
    rec["provenance"]["consent_status"] = "owned"
    store.put(rec)

    for projection in ("redacted", "absent"):
        out = tmp_path / f"export-{projection}.auditum"
        akousma_to_auditum(
            rec,
            store=store,
            output_path=out,
            target_projection=projection,
            include_audio=False,
            local_only=False,
        )
        container = auditum.load_container(out)
        all_bytes = container.manifest_raw + b"".join(container.payloads.values())
        assert wav52_b64.encode("ascii") not in all_bytes
        assert wav52 not in all_bytes
        for secret in (
            b"secret-private-mode",
            b"secret-private-model",
            b"restricted-ns-mode",
            b"restricted-ns-model",
        ):
            assert secret not in all_bytes
        layers, _ = bridge._extract_layers_and_disclosures(container)
        assert not bridge.has_inline_audio_payload(layers)
        obs_layers = [l for l in layers.values() if l.get("kind") == "observation"]
        for obs in obs_layers:
            assert not any(r.get("kind") == "embedding" for r in obs.get("feature_refs", []))
            assert obs.get("listening_mode") is None
            assert obs.get("apparatus", {}).get("model_id") is None
            assert obs.get("input_rendition", {}).get("transformations") == ["mono_mixdown"]

    # Private human account also omits observation enrichment and standard embedding descriptors.
    priv_rec = new_akousma(
        originating_app="akousmata",
        origin="file",
        audio={"asset_id": "asset_priv_acct", "content_hash": "2" * 64, "duration_seconds": 1.0},
        listening={
            "human.note": {
                "summary": "Private diary",
                "payload": {"notes": "do not expose", "listening_mode": "private-diary-mode"},
            },
            "clap.local": {
                "payload": {
                    "listening_mode": "should-not-enrich-private-account",
                    "embedding": {"space": _CLAP_SPACE, "vector": [0.5, 0.5, 0.5, 0.5]},
                }
            },
        },
        extensions={"akousmata.app": {"human_record": {"privacy": "private", "owner_listener_id": "human-1"}}},
    )
    priv_out = tmp_path / "priv-redacted.auditum"
    akousma_to_auditum(
        priv_rec,
        store=store,
        output_path=priv_out,
        target_projection="redacted",
        include_audio=False,
        local_only=False,
    )
    priv_container = auditum.load_container(priv_out)
    priv_layers, _ = bridge._extract_layers_and_disclosures(priv_container)
    for obs in (l for l in priv_layers.values() if l.get("kind") == "observation"):
        assert "listening_mode" not in obs
        assert not any(r.get("kind") == "embedding" for r in obs.get("feature_refs", []))
    store.close()


def test_plural_listenings_embedding_scoping_dedup_and_orientation_precedence(tmp_path: Path) -> None:
    from akousma import auditum_bridge as bridge

    space_a = {**_CLAP_SPACE, "model": "space/model-a"}
    space_b = {**_CLAP_SPACE, "model": "space/model-b"}
    shared_vec = [0.5, 0.5, 0.5, 0.5]
    cov_sha = "1" * 64
    explicit_orientation_sha = "2" * 64

    rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "asset_plural_1", "content_hash": "3" * 64, "duration_seconds": 2.0},
        covenant={"id": "cov-plural", "sha256": cov_sha},
        listening={
            "human.note": {
                "summary": "Human heard wind",
                "payload": {"heard": True, "listening_claims": {"heard": [{"statement": "wind"}]}},
            },
            "clap.local": {
                "summary": "Model CLAP pass",
                "payload": {
                    "listening_mode": "signal-inspection",
                    "orientation_sha256": explicit_orientation_sha,
                    "embeddings": [
                        {"space": space_a, "vector": shared_vec},
                        {"space": space_b, "vector": shared_vec},
                    ],
                },
            },
        },
        auditum={
            "contract": "earworm/auditum/v2",
            "listenings": [
                {
                    "listening_id": "lis_human_1",
                    "listener_type": "human",
                    "listener_id": "human:eme",
                    "report_namespace": "human.note",
                    "created_at": "2026-12-28T10:00:00Z",
                },
                {
                    "listening_id": "lis_model_1",
                    "listener_type": "agent",
                    "listener_id": "model:clap",
                    "report_namespace": "clap.local",
                    "created_at": "2026-12-28T10:00:01Z",
                },
            ],
            "route_decisions": [],
        },
    )

    out = tmp_path / "plural.auditum"
    akousma_to_auditum(rec, output_path=out, target_projection="full", include_audio=False)
    container = auditum.load_container(out)
    layers, _ = bridge._extract_layers_and_disclosures(container)
    obs_by_listener = {
        l["listener"]["id"]: l for l in layers.values() if l.get("kind") == "observation"
    }
    assert set(obs_by_listener) == {"human:eme", "model:clap"}

    human_obs = obs_by_listener["human:eme"]
    model_obs = obs_by_listener["model:clap"]

    # Human observation has NO machine embeddings and falls back to covenant sha256.
    assert "feature_refs" not in human_obs
    assert human_obs["orientation_sha256"] == cov_sha

    # Model observation owns BOTH distinct embedding space descriptors sharing one .f32 blob
    # and prioritizes explicit orientation_sha256 over the covenant digest.
    assert model_obs["orientation_sha256"] == explicit_orientation_sha
    emb_refs = [r for r in model_obs.get("feature_refs", []) if r.get("kind") == "embedding"]
    assert len(emb_refs) == 2
    assert {r["embedding_space"]["model"] for r in emb_refs} == {"space/model-a", "space/model-b"}
    assert len({r["sha256"] for r in emb_refs}) == 1
    f32_entries = [p for p in container.manifest["entries"] if p.endswith(".f32")]
    assert len(f32_entries) == 1

    extracted = auditum.extract_embeddings(out)
    assert len(extracted) == 2
    assert len({e.space_id for e in extracted}) == 2


@pytest.mark.parametrize(
    "bad_field,bad_value",
    [
        ("source_time_range_ms", [-10, 50]),
        ("source_time_range_ms", [900, 100]),
        ("target_time_range_ms", [-1, 0]),
        ("target_time_range_ms", [500, 100]),
        ("source_time_range_ms", [True, 100]),
        ("target_time_range_ms", [100]),
    ],
)
def test_invalid_relation_subclip_ranges_rejected_before_export(
    tmp_path: Path, bad_field: str, bad_value: object
) -> None:
    store = AkousmataStore(tmp_path / "store")
    rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "asset_bad_rng", "content_hash": "4" * 64, "duration_seconds": 2.0},
    )
    rid = store.put(rec)
    bad_payload = {
        "type": "answers",
        "target_akousma_id": "akm_01TARGET0000000000000000",
        bad_field: bad_value,
    }
    with pytest.raises(ValueError, match=bad_field):
        store.append_overlay(rid, kind="relation", payload=bad_payload)

    bad_overlay = {
        "overlay_id": "ov_bad_rng",
        "kind": "relation",
        "created_at": "2026-12-28T14:10:00Z",
        "target_akousma_id": rid,
        "target_record_sha256": canonical_legacy_sha256(rec),
        "parent_overlay_ids": [],
        "actor": "curator",
        "payload": bad_payload,
    }
    with pytest.raises(ValueError, match=bad_field):
        akousma_to_auditum(
            rec,
            store=store,
            output_path=tmp_path / "bad.auditum",
            include_audio=False,
            overlays=[bad_overlay],
        )
    store.close()


def test_legacy_record_with_unsupported_optional_metadata_exports_cleanly(tmp_path: Path) -> None:
    rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "asset_legacy_meta", "content_hash": "5" * 64, "duration_seconds": 1.0},
        listening={
            "legacy.model": {
                "summary": "Legacy model output with malformed optional metadata",
                "payload": {
                    "listening_claims": {"heard": [{"statement": "rain"}]},
                    "input_rendition": {
                        "representation_form": "unsupported-form",
                        "binding_basis": "guessed",
                        "channels": 0,
                        "sample_rate_hz": 0,
                        "start_sample": 10,
                        "end_sample": 5,
                        "start_ms": -5,
                        "end_ms": -1,
                    },
                    "context_policy": "informed",
                    "context_layer_ids": 12345,
                    "telemetry": {"status": ["unhashable"], "latency_ms": -1, "input_tokens": "bad"},
                    "claim_permissions": {"heard_allowed": False},
                    "reading_convention": {"id": "", "revision": 42},
                    "apparatus": {"aperture_hz": [500, 100]},
                },
            }
        },
    )
    out = tmp_path / "legacy-meta.auditum"
    akousma_to_auditum(rec, output_path=out, target_projection="full", include_audio=False)
    report = auditum.verify(out)
    assert report.ok
    restored = auditum_to_akousma(out, verify_legacy_digest=True)
    assert canonical_legacy_sha256(restored) == canonical_legacy_sha256(rec)

    container = auditum.load_container(out)
    obs = next(
        l for p, raw in container.payloads.items()
        if p.startswith("layers/sha256/")
        for l in [auditum.parse_json_strict(raw)]
        if l.get("kind") == "observation"
    )
    assert "input_rendition" not in obs
    assert "context_policy" not in obs
    assert "telemetry" not in obs
    assert "claim_permissions" not in obs
    assert "reading_convention" not in obs
    assert "apparatus" not in obs


def test_external_tier0_urn_cannot_hijack_canonical_binding_and_newest_wins(tmp_path: Path) -> None:
    store = AkousmataStore(tmp_path / "store")
    rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "asset_canon_1", "content_hash": "6" * 64, "duration_seconds": 1.0},
    )
    rec["created_at"] = "2026-01-01T00:00:00Z"
    rid = store.put(rec)

    # External Tier 0 archive claiming urn:sfl:akousma:<rid> must NOT hijack akousma_id binding.
    ext_dir = tmp_path / "ext_tier0"
    auditum.init_bundle(
        ext_dir,
        subject="External URN collision",
        created_at="2026-12-31T23:59:59Z",
        logical_ids=[f"urn:sfl:akousma:{rid}"],
    )
    ext_summary = store.put_auditum(ext_dir)
    assert ext_summary["is_sfl_akousma"] is False
    assert ext_summary["akousma_id"] is None
    assert store.list_auditums(akousma_id=rid) == []
    assert store.canonical_auditum_for(rid) is None

    # Forged SFL archive claiming rid with different content must also be ignored by canonical_auditum_for.
    forged = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "asset_forged", "content_hash": "7" * 64, "duration_seconds": 9.0},
    )
    forged["akousma_id"] = rid
    forged["created_at"] = "2026-12-30T00:00:00Z"
    forged_out = tmp_path / "forged.auditum"
    akousma_to_auditum(forged, output_path=forged_out, include_audio=False)
    store.put_auditum(forged_out)
    assert store.canonical_auditum_for(rid) is None

    # Genuine canonical export resolves cleanly, and a newer snapshot supersedes an older one.
    snap1 = tmp_path / "snap1.auditum"
    akousma_to_auditum(rec, store=store, output_path=snap1, target_projection="full", include_audio=False)
    s1 = store.put_auditum(snap1)
    assert store.canonical_auditum_for(rid)["genesis_id"] == s1["genesis_id"]

    store.append_overlay(
        rid,
        kind="summary_rename",
        payload={"summary": "Updated summary"},
        created_at="2026-01-02T00:00:00Z",
    )
    snap2 = tmp_path / "snap2.auditum"
    store.export_record_as_auditum(rid, output_path=snap2, target_projection="full", include_audio=False)
    s2 = store.put_auditum(snap2)
    resolved = store.canonical_auditum_for(rid)
    assert resolved is not None
    assert resolved["genesis_id"] == s2["genesis_id"]
    assert resolved["head_ids"] == s2["head_ids"]
    store.close()
