"""Regression tests for auditum 0.3.0 (v1.0-draft3) support in akousma.auditum_bridge."""

from __future__ import annotations

import hashlib
import io
import json
import math
import struct
import wave
from pathlib import Path

import akousma
import auditum
import pytest
from akousma.auditum_bridge import (
    _extract_layers_and_disclosures,
    akousma_to_auditum,
    auditum_extract_overlays,
    auditum_public_evidence,
    auditum_summary_for_index,
    auditum_to_akousma,
)
from akousma.store import AkousmataStore

_SPACE = {
    "model": "laion/larger_clap_general",
    "revision": "ada0c23a36c4e8582805bb38fec3905903f18b41",
    "preprocessing_sha256": "45c177e763967b5846c3335cde454610919ebe36de26740800d7541502ca4058",
    "dimensions": 4,
    "pooling": "projected L2",
    "metric": "cosine",
}


def _make_wav_bytes(sample_rate: int = 16000, samples: int = 160) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(
            b"".join(
                struct.pack("<h", int(9000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)))
                for i in range(samples)
            )
        )
    return buf.getvalue()


def _make_policy_doc(
    *,
    policy_id: str,
    source_sha256: str,
    constraints: dict | None = None,
) -> dict:
    doc = {
        "schema": auditum.POLICY_SCHEMA,
        "policy_id": policy_id,
        "source_document_sha256": source_sha256,
        "constraints": constraints or {},
    }
    return auditum.validate_policy(doc)


def test_embedding_sets_representation_class_and_reconstructability(tmp_path: Path) -> None:
    rec = akousma.new_akousma(
        audio={"asset_id": "emb_d3", "duration_seconds": 1.0},
        originating_app="oida",
        summary="Draft3 embedding metadata check",
        listening={
            "oida.clap": {
                "summary": "CLAP vector",
                "payload": {
                    "embedding": {"space": _SPACE, "vector": [0.5, 0.5, 0.5, 0.5]},
                    "mode_frame": {
                        "family": "ecological_mediated_lineage",
                        "mode_id": "ecological-posthuman",
                        "role": "primary",
                        "causal_situation": "acousmatic_contextual",
                    },
                    "tier_category": "ecology_context",
                    "submode": "soundscape",
                },
            }
        },
    )
    out = tmp_path / "emb_d3.auditum"
    akousma_to_auditum(rec, output_path=out, target_projection="full")

    container = auditum.load_container(out)
    layers, _ = _extract_layers_and_disclosures(container)
    obs = [layer for layer in layers.values() if layer.get("kind") == "observation"]
    assert len(obs) == 1
    layer = obs[0]

    assert layer["mode_frame"] == {
        "family": "ecological_mediated_lineage",
        "mode_id": "ecological-posthuman",
        "role": "primary",
        "causal_situation": "acousmatic_contextual",
    }
    assert layer["tiers"][0]["category"] == "ecology_context"
    assert layer["tiers"][0]["submode"] == "soundscape"
    fref = next(r for r in layer["feature_refs"] if r.get("dtype") == "float32")
    assert fref["representation_class"] == "embedding"
    assert fref["reconstructability"] == "non_invertible_summary"
    assert auditum.validate_feature_reconstructability(fref) == "non_invertible_summary"

    summary = auditum_summary_for_index(out)
    assert summary["mode_frames"] == [layer["mode_frame"]]
    assert summary["tier_categories"] == ["ecology_context"]
    assert summary["reconstructability_states"] == ["non_invertible_summary"]

    roundtripped = auditum_to_akousma(out, verify_legacy_digest=True)
    assert roundtripped == rec


def test_orientation_mode_mapping_and_unknown_omission(tmp_path: Path) -> None:
    rec = akousma.new_akousma(
        audio={"asset_id": "modes_d3", "duration_seconds": 1.0},
        originating_app="oida",
        listening={
            "oida.a": {"payload": {"orientation_mode": "forensic-archival", "category": "governance_absence"}},
            "oida.b": {"payload": {"akouo_mode": "voice_speech"}},
            "oida.c": {"payload": {"orientation_mode": "custom-unknown-mode"}},
        },
        auditum=akousma.auditum(
            listenings=[
                {
                    "listening_id": "l1",
                    "listener_id": "oida:a",
                    "listener_type": "agent",
                    "created_at": "2026-08-01T00:00:00Z",
                    "report_namespace": "oida.a",
                    "contract": "akouo/v0.9",
                },
                {
                    "listening_id": "l2",
                    "listener_id": "oida:b",
                    "listener_type": "agent",
                    "created_at": "2026-08-01T00:00:01Z",
                    "report_namespace": "oida.b",
                    "contract": "akouo/v0.9",
                },
                {
                    "listening_id": "l3",
                    "listener_id": "oida:c",
                    "listener_type": "agent",
                    "created_at": "2026-08-01T00:00:02Z",
                    "report_namespace": "oida.c",
                    "contract": "akouo/v0.9",
                },
            ],
            route_decisions=[
                akousma.route_decision(
                    "d1",
                    gate="inference",
                    outcome="proceed",
                    subject="multi-mode",
                    reason="test",
                    actor="oida",
                    decided_at="2026-08-01T00:00:00Z",
                )
            ],
        ),
    )
    out = tmp_path / "modes.auditum"
    akousma_to_auditum(rec, output_path=out)
    layers, _ = _extract_layers_and_disclosures(auditum.load_container(out))
    by_id = {layer["listener"]["id"]: layer for layer in layers.values() if layer["kind"] == "observation"}
    assert by_id["oida:a"]["mode_frame"] == {
        "family": "critical_evidentiary_sovereign",
        "mode_id": "forensic-archival",
    }
    assert by_id["oida:a"]["tiers"][0]["category"] == "governance_absence"
    assert by_id["oida:b"]["mode_frame"] == {
        "family": "semantic_vocal_symbolic",
        "mode_id": "voice_speech",
    }
    assert "mode_frame" not in by_id["oida:c"]


def test_policy_ref_fail_closed_and_policy_conformance_enforcement(tmp_path: Path) -> None:
    cov_sha = hashlib.sha256(b"listening-policy-source").hexdigest()
    rec = akousma.new_akousma(
        audio={"asset_id": "pol_d3", "duration_seconds": 1.0},
        originating_app="oida",
        summary="Policy-governed clip",
        listening={
            "oida.mode": {
                "summary": "Mode check",
                "payload": {"listening_mode": "voice-speech"},
            }
        },
        covenant=akousma.covenant(
            "studio-policy/1",
            name="Studio policy",
            sha256_hex=cov_sha,
            rules_applied=["no-voice-transcripts"],
        ),
    )

    # Non-local export without matching policy or explicit opt-in MUST fail closed
    with pytest.raises(auditum.AuditumError) as exc_info:
        akousma_to_auditum(rec, output_path=tmp_path / "blocked.auditum", target_projection="absent")
    assert exc_info.value.code == auditum.AUDITUM_E_POLICY_VIOLATION

    # Passing a matching policy that allows voice-speech passes verification & export
    allow_policy = _make_policy_doc(
        policy_id="studio-policy/1",
        source_sha256=cov_sha,
        constraints={"listening_modes": {"allow": ["voice-speech"]}},
    )
    ok_path = tmp_path / "allowed.auditum"
    akousma_to_auditum(
        rec,
        output_path=ok_path,
        target_projection="absent",
        policies=[allow_policy],
    )
    summary = auditum_summary_for_index(ok_path, policies=[allow_policy])
    assert summary["policy_status"] == "conformant"
    assert summary["policy_violations"] == []

    pub = auditum_public_evidence(ok_path, policies=[allow_policy])
    assert pub["policy_conformance"]["status"] == "conformant"
    assert pub["policy_conformance"]["policy_count"] == 1
    assert pub["policy_conformance"]["violation_count"] == 0

    # Passing a stricter policy denying voice-speech fails closed on export and import
    deny_policy = _make_policy_doc(
        policy_id="studio-policy/1",
        source_sha256=cov_sha,
        constraints={"listening_modes": {"deny": ["voice-speech"]}},
    )
    with pytest.raises(auditum.AuditumError) as deny_exc:
        akousma_to_auditum(
            rec,
            output_path=tmp_path / "denied_export.auditum",
            target_projection="absent",
            policies=[deny_policy],
        )
    assert deny_exc.value.code == auditum.AUDITUM_E_POLICY_VIOLATION

    with pytest.raises(ValueError, match="AUDITUM_E_POLICY_VIOLATION"):
        auditum_to_akousma(ok_path, policies=[deny_policy])
    with pytest.raises(ValueError, match="AUDITUM_E_POLICY_VIOLATION"):
        auditum_summary_for_index(ok_path, policies=[deny_policy])


def test_verified_auditum_reports_current_policy_without_reindexing(tmp_path: Path) -> None:
    digest = hashlib.sha256(b"current-policy-source").hexdigest()
    policy = _make_policy_doc(
        policy_id="studio-policy/1",
        source_sha256=digest,
        constraints={"listening_modes": {"allow": ["voice-speech"]}},
    )
    rec = akousma.new_akousma(
        audio={"asset_id": "current_policy", "duration_seconds": 1.0},
        originating_app="oida",
        summary="Policy-governed clip",
        listening={"oida.mode": {"summary": "mode", "payload": {"listening_mode": "voice-speech"}}},
        covenant=akousma.covenant("studio-policy/1", sha256_hex=digest),
    )
    archive = tmp_path / "current.auditum"
    akousma_to_auditum(rec, output_path=archive, target_projection="full", policies=[policy])
    with AkousmataStore(tmp_path / "store") as store:
        indexed = store.put_auditum(archive)
        gid = indexed["genesis_id"]
        assert indexed["policy_status"] == "unverified_external_policy"
        verified = store.verified_auditum(gid, policies=[policy])[0]
        assert verified["policy_status"] == "conformant"
        assert verified["policy_violations"] == []
        assert store.get_auditum(gid) == indexed

        # A previous match does not establish conformance for later readers.
        assert store.put_auditum(archive, policies=[policy])["policy_status"] == "conformant"
        assert store.verified_auditum(gid, policies=[])[0]["policy_status"] == "unverified_external_policy"
        assert store.verified_auditum(gid)[0]["policy_status"] == "unverified_external_policy"


def test_reconstructability_gate_blocks_release_and_forgetting_cascades(tmp_path: Path) -> None:
    wav = _make_wav_bytes()
    wav_sha = hashlib.sha256(wav).hexdigest()
    bundle = tmp_path / "recon.auditum.d"
    _, _, gid = auditum.init_bundle(
        bundle,
        subject="Reconstructability gate test",
        media_files=[("m0", wav, "wav", "audio/wav")],
    )

    # 1. complex64 STFT (reconstructable_spectral)
    stft_raw = auditum.encode_tensor([[(1.0, 0.5), (0.2, -0.3)]], [1, 2], "complex64")
    stft_sha = hashlib.sha256(stft_raw).hexdigest()
    stft_ref = {
        "sha256": stft_sha,
        "mime": "application/octet-stream",
        "kind": "stft",
        "path": f"features/sha256/{stft_sha}.c64",
        "dtype": "complex64",
        "representation_class": "spectral_tensor",
        "reconstructability": "reconstructable_spectral",
        "source_media_ref": "m0",
        "source_media_sha256": wav_sha,
        "tensor": {"shape": [1, 2], "axes": ["time", "freq"], "layout": "c_contiguous_le"},
        "spectral": {"transform": "stft", "sample_rate_hz": 16000, "phase_preserved": True},
    }

    # 2. public-decoder codec tokens (invertible_codec_tokens)
    tok_raw = auditum.encode_tensor([[1, 2, 3, 4]], [1, 4], "uint16")
    tok_sha = hashlib.sha256(tok_raw).hexdigest()
    tok_ref = {
        "sha256": tok_sha,
        "mime": "application/octet-stream",
        "kind": "codec_tokens",
        "path": f"features/sha256/{tok_sha}.bin",
        "dtype": "uint16",
        "representation_class": "codec_tokens",
        "reconstructability": "invertible_codec_tokens",
        "source_media_ref": "m0",
        "source_media_sha256": wav_sha,
        "tensor": {"shape": [1, 4], "axes": ["codebook", "frame"], "layout": "c_contiguous_le"},
        "codec_space": {
            "codec_id": "example-rvq",
            "frame_rate_hz": 50.0,
            "n_codebooks": 1,
            "decoder_available_publicly": True,
        },
    }

    # 3. unclassified binary blob (unknown -> fail-closed reconstructable)
    unk_raw = b"\x01\x02\x03\x04\x05\x06\x07\x08"
    unk_sha = hashlib.sha256(unk_raw).hexdigest()
    unk_ref = {
        "sha256": unk_sha,
        "mime": "application/octet-stream",
        "kind": "raw_state",
        "path": f"features/sha256/{unk_sha}.bin",
        "dtype": "binary",
        "source_media_ref": "m0",
        "source_media_sha256": wav_sha,
    }

    # 4. non-invertible 1D embedding (must survive forgetting cascade)
    emb_ref, _, emb_raw = auditum.build_embedding_feature(
        [0.4, 0.3, 0.2, 0.1],
        _SPACE,
        reidentification_risk="low",
    )
    emb_ref["representation_class"] = "embedding"
    emb_ref["reconstructability"] = "non_invertible_summary"
    emb_sha = emb_ref["sha256"]

    auditum.append_layer(
        bundle,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "dsp-lab"},
            "time_basis": "unanchored",
            "media_ref": "m0",
            "tiers": [],
            "feature_refs": [stft_ref, tok_ref, unk_ref, emb_ref],
        },
        parent_ids=[gid],
        features=[
            (stft_raw, "c64", "application/octet-stream"),
            (tok_raw, "bin", "application/octet-stream"),
            (unk_raw, "bin", "application/octet-stream"),
            (emb_raw, "f32", "application/octet-stream"),
        ],
    )
    assert auditum.verify(bundle).ok

    # Non-local redacted projection with NO media release strips all 3 reconstructable/unknown features
    projected = tmp_path / "projected.auditum.d"
    ctx = {
        "destination_audience": "public",
        "evaluation_time": "2026-08-01T00:00:00Z",
        "public_fields_reviewed": True,
        "approved_feature": [stft_sha, tok_sha, unk_sha, emb_sha],
    }
    auditum.project(
        bundle,
        projected,
        target_projection="redacted",
        authority="steward",
        strip_unreleased_media=True,
        context=ctx,
    )
    proj_container = auditum.load_container(projected)
    proj_feats = sorted(p for p in proj_container.payloads if p.startswith("features/"))
    assert proj_feats == [f"features/sha256/{emb_sha}.f32"]

    # Forgetting cascade removes stft/tok/unk when media is pruned while keeping the 1D embedding
    tombstone_id, _manifest = auditum.forget_items(
        bundle,
        pruned_media_sha256=[wav_sha],
        cascade_reconstructable_features=True,
        authority="owner",
        reason="withdraw source audio",
    )
    tombstone_hex = tombstone_id.removeprefix("sha256:")
    tombstone = json.loads((bundle / "layers" / "sha256" / f"{tombstone_hex}.json").read_text(encoding="utf-8"))
    assert set(tombstone["pruned_feature_sha256"]) == {stft_sha, tok_sha, unk_sha}
    post_report = auditum.verify(bundle, approved_pruning=[(gid, tombstone_id, "encounter")])
    assert post_report.ok, post_report.errors
    post_feats = sorted(p for p in auditum.load_container(bundle).payloads if p.startswith("features/"))
    assert post_feats == [f"features/sha256/{emb_sha}.f32"]


def test_derivation_source_genesis_ids_and_draft3_collection(tmp_path: Path) -> None:
    parent_bundle = tmp_path / "parent.auditum.d"
    _, _, parent_gid = auditum.init_bundle(parent_bundle, subject="Field source")
    child_bundle = tmp_path / "child.auditum.d"
    _, _, child_gid = auditum.init_bundle(child_bundle, subject="Generated child")
    auditum.append_layer(
        child_bundle,
        {
            "kind": "derivation",
            "operation": "text_to_audio_generation",
            "reversibility": "irreversible",
            "new_subject": True,
            "source_genesis_ids": [parent_gid],
            "actor": {"type": "model", "id": "germ"},
        },
        parent_ids=[child_gid],
    )
    child_packed = tmp_path / "child.auditum"
    auditum.pack(child_bundle, child_packed)

    summary = auditum_summary_for_index(child_packed)
    assert summary["source_genesis_ids"] == [parent_gid]

    cov_sha = hashlib.sha256(b"collection-orientation").hexdigest()
    collection = auditum.validate_collection(
        {
            "schema": "auditum.collection/1",
            "collection_id": "col_d3_test",
            "collection_kind": "constellation",
            "missing_member_policy": "surface_absence",
            "title": "Draft3 test collection",
            "created_at": "2026-08-01T00:00:00Z",
            "orientation_sha256": cov_sha,
            "policy_ref": {
                "policy_id": "studio-policy/1",
                "policy_sha256": cov_sha,
                "content_included": False,
            },
            "child_collections": [{"collection_id": "sub-1"}],
            "members": [
                {"genesis_id": parent_gid, "status": "present", "head_ids": [parent_gid]},
                {"genesis_id": child_gid, "status": "present", "head_ids": summary["head_ids"]},
            ],
        }
    )
    assert collection["schema"] == "auditum.collection/1"
    assert collection["child_collections"] == [{"collection_id": "sub-1"}]

    with AkousmataStore(tmp_path / "store") as store:
        indexed = store.put_auditum(child_packed)
        assert indexed["source_genesis_ids"] == [parent_gid]


def test_extract_overlays_forwards_policies_fail_closed(tmp_path: Path) -> None:
    cov_sha = hashlib.sha256(b"overlay-policy-source").hexdigest()
    rec = akousma.new_akousma(
        audio={"asset_id": "ov_pol_1", "duration_seconds": 1.0},
        originating_app="oida",
        summary="Overlay policy check",
        listening={"oida.mode": {"summary": "mode", "payload": {"listening_mode": "voice-speech"}}},
        covenant=akousma.covenant("overlay-policy/1", sha256_hex=cov_sha),
    )
    allow_policy = _make_policy_doc(
        policy_id="overlay-policy/1",
        source_sha256=cov_sha,
        constraints={"listening_modes": {"allow": ["voice-speech"]}},
    )
    deny_policy = _make_policy_doc(
        policy_id="overlay-policy/1",
        source_sha256=cov_sha,
        constraints={"listening_modes": {"deny": ["voice-speech"]}},
    )
    with AkousmataStore(tmp_path / "store") as store:
        rid = store.put(rec)
        store.append_overlay(rid, kind="summary_rename", payload={"summary": "Renamed clip"})
        archive = tmp_path / "ov_pol.auditum"
        store.export_record_as_auditum(rid, archive, target_projection="full", policies=[allow_policy])

        overlays = auditum_extract_overlays(archive, policies=[allow_policy])
        assert len(overlays) == 1
        assert overlays[0]["payload"]["summary"] == "Renamed clip"

        with pytest.raises(ValueError, match="AUDITUM_E_POLICY_VIOLATION"):
            auditum_extract_overlays(archive, policies=[deny_policy])

        # Store verified_auditum and put_auditum forward policies too
        with pytest.raises(ValueError, match="AUDITUM_E_POLICY_VIOLATION"):
            store.put_auditum(archive, policies=[deny_policy])
        admitted = store.put_auditum(archive, policies=[allow_policy])
        assert admitted["policy_status"] == "conformant"
        with pytest.raises(ValueError, match="AUDITUM_E_POLICY_VIOLATION"):
            store.verified_auditum(admitted["genesis_id"], policies=[deny_policy])


def test_pruned_feature_sha256_preserved_in_summary_and_store_registry(tmp_path: Path) -> None:
    wav = _make_wav_bytes()
    wav_sha = hashlib.sha256(wav).hexdigest()
    bundle = tmp_path / "feat_cut.auditum.d"
    _, _, gid = auditum.init_bundle(
        bundle,
        subject="Feature forgetting ledger test",
        media_files=[("m0", wav, "wav", "audio/wav")],
    )
    stft_raw = auditum.encode_tensor([[(1.0, 0.2), (0.3, -0.4)]], [1, 2], "complex64")
    stft_sha = hashlib.sha256(stft_raw).hexdigest()
    stft_ref = {
        "sha256": stft_sha,
        "mime": "application/octet-stream",
        "kind": "stft",
        "path": f"features/sha256/{stft_sha}.c64",
        "dtype": "complex64",
        "representation_class": "spectral_tensor",
        "reconstructability": "reconstructable_spectral",
        "source_media_ref": "m0",
        "source_media_sha256": wav_sha,
        "tensor": {"shape": [1, 2], "axes": ["time", "freq"], "layout": "c_contiguous_le"},
        "spectral": {"transform": "stft", "sample_rate_hz": 16000, "phase_preserved": True},
    }
    auditum.append_layer(
        bundle,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "dsp"},
            "time_basis": "unanchored",
            "media_ref": "m0",
            "tiers": [],
            "feature_refs": [stft_ref],
        },
        parent_ids=[gid],
        features=[(stft_raw, "c64", "application/octet-stream")],
    )
    tombstone_id, _ = auditum.forget_items(
        bundle,
        pruned_media_sha256=[wav_sha],
        cascade_reconstructable_features=True,
        authority="owner",
        reason="withdraw media and reconstructable feature",
    )
    packed = tmp_path / "feat_cut.auditum"
    auditum.pack(bundle, packed)

    summary = auditum_summary_for_index(packed)
    assert summary["forgetting_tombstones"][0]["pruned_feature_sha256"] == [stft_sha]

    approval = (gid, tombstone_id, "encounter")
    with AkousmataStore(tmp_path / "store") as store:
        indexed = store.put_auditum(packed, approved_pruning=[approval])
        assert indexed["pruning"] == "authorized_pruned"
        assert store._auditum_tombstone_registry()[gid]["pruned_feature_sha256"] == [stft_sha]

        # Simulate a legacy auditum_cuts row missing pruned_feature_sha256 and confirm monotonic upgrade
        legacy_targets = {
            "pruned_layer_ids": [],
            "pruned_media_sha256": [wav_sha],
            "pruned_disclosure_ids": [],
        }
        store.conn.execute(
            "UPDATE auditum_cuts SET targets=? WHERE genesis_id=? AND layer_id=? AND scope=?",
            (json.dumps(legacy_targets), gid, tombstone_id, "encounter"),
        )
        store.conn.commit()
        assert "pruned_feature_sha256" not in store._auditum_tombstone_registry()[gid]

        store.put_auditum(packed, approved_pruning=[approval])
        assert store._auditum_tombstone_registry()[gid]["pruned_feature_sha256"] == [stft_sha]
