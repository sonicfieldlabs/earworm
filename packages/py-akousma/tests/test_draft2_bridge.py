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
