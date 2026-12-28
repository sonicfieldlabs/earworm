"""Lossless bidirectional bridge between Earworm akousma records (v1.0-v1.9) and Auditum Record (auditum/1).

Implements the opt-in ``org.sonicfieldlabs.akousma/1`` profile over vendor-agnostic
``auditum/1`` containers:
- Preserves original pre-JCS canonical JSON SHA-256 in ``legacy_digests[]`` and
  ``urn:sfl:akousma:<akousma_id>`` in Core ``manifest.logical_ids[]``.
- Isolates ``location``, ``_private_answers``, private human notes, and local store
  ``audio.uri`` strings into Merkle-isolated ``disclosures/sha256/<hex>.json`` blobs.
- Maps covenants to ``governance`` ``policy_ref`` layers with ``content_included: false``
  (zero raw covenant prose).
- Offloads heavy DSP/spectral/similarity arrays into ``features/sha256/<hex>.json``
  referenced by observation ``feature_refs[]`` and re-hydrated losslessly on import.
- Indexes arbitrary external Tier 0 ``.auditum`` archives with zero SFL extensions via
  ``auditum_summary_for_index()``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import tempfile
from copy import deepcopy
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import auditum
from auditum.container import MANIFEST_NAME, load_container
from auditum.jcs import canonicalize_bytes, sha256_jcs_hex, verify_canonical_jcs
from jsonschema import Draft7Validator

from .retained_policy import blocks_untyped_prose, retained_covenant

AUDITUM_AKOUSMA_PROFILE_ID = "org.sonicfieldlabs.akousma/1"
AUDITUM_CORE_PROFILE_ID = "auditum.core/1"
AUDITUM_GOVERNANCE_PROFILE_ID = "auditum.governance/1"
LEGACY_CANONICALIZATION = "python-json-sort-keys"
FEATURE_OFFLOAD_THRESHOLD_BYTES = 16 * 1024

_PROFILE_SCHEMA_PATH = Path(__file__).with_name("auditum-akousma-profile.schema.json")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_LAYER_PATH_RE = re.compile(r"^layers/sha256/([0-9a-f]{64})\.json$")
_DISCLOSURE_PATH_RE = re.compile(r"^disclosures/sha256/([0-9a-f]{64})\.json$")
_FEATURE_PATH_RE = re.compile(r"^features/sha256/([0-9a-f]{64})\.([a-z0-9]{1,16})$")
_AKOUSMA_URN_PREFIX = "urn:sfl:akousma:"

_LOCATION_FIELD_NAMES = frozenset({
    "location",
    "location_set",
})

_PRIVATE_FIELD_NAMES = frozenset({
    "_private_answers",
    "private_answers",
    "private_note",
    "private_notes",
    "_private",
    "_private_notes",
    "private_profile",
    "human_profile",
})

_FEATURE_OFFLOAD_KEYS = frozenset({
    "similarityVector",
    "similarity_vector",
    "embeddings",
    "embedding",
    "spectrogram",
    "mel_spectrogram",
    "spectral_frames",
    "frames",
    "features",
    "vector",
    "samples",
})

_COVENANT_SAFE_KEYS = frozenset({
    "id",
    "name",
    "version",
    "contract",
    "sha256",
    "extends",
    "rules_applied",
    "withheld",
    "commitments",
    "note",
})

_KNOWN_RECORD_KEYS = frozenset({
    "akousma_id",
    "schema_version",
    "created_at",
    "session_id",
    "record_kind",
    "subject",
    "summary",
    "audio",
    "provenance",
    "capture",
    "covenant",
    "listening",
    "auditum",
    "lineage",
    "tags",
    "annotations",
    "extensions",
    "location",
})

_MIME_BY_EXT: dict[str, str] = {
    "wav": "audio/wav",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "aiff": "audio/aiff",
    "aif": "audio/aiff",
    "webm": "audio/webm",
}

_CLAIM_BASIS_MAP: dict[str, str] = {
    "heard": "observed",
    "measured": "measured",
    "inferred": "inferred",
    "interpreted": "interpreted",
    "speculative": "uncertain",
    "undetermined": "uncertain",
}

_LISTENER_TYPE_MAP: dict[str, str] = {
    "human": "human",
    "sensor": "sensor",
    "ensemble": "ensemble",
    "agent": "model",
    "hybrid": "ensemble",
    "community": "ensemble",
    "institution": "ensemble",
    "habitat": "sensor",
    "other_animal": "human",
    "other": "model",
}

_DISAGREEMENT_STATUS_MAP: dict[str, str] = {
    "preserved": "open",
    "resolved": "resolved",
    "undetermined": "undetermined",
}


def _nonfinite(value: Any) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_nonfinite(item) for item in value.values())
    if isinstance(value, list):
        return any(_nonfinite(item) for item in value)
    return False


def canonical_legacy_sha256(record: dict[str, Any]) -> str:
    """Compute pre-JCS canonical SHA-256 of an akousma dict (python-json-sort-keys)."""
    raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_auditum_akousma_profile_schema() -> dict[str, Any]:
    return json.loads(_PROFILE_SCHEMA_PATH.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _cached_profile_validator() -> Draft7Validator:
    return Draft7Validator(load_auditum_akousma_profile_schema())


def validate_auditum_akousma_profile(profile: Any) -> list[str]:
    """Validate an ext['org.sonicfieldlabs.akousma/1'] payload against its canonical schema."""
    if _nonfinite(profile):
        return ["<root>: profile must contain only finite JSON numbers"]
    validator = _cached_profile_validator()
    return [
        f"{'/'.join(str(p) for p in err.path) or '<root>'}: {err.message}"
        for err in sorted(validator.iter_errors(profile), key=lambda e: list(e.path))
    ]


def _normalize_rfc3339(ts: Any) -> str:
    if isinstance(ts, str):
        if re.fullmatch(
            r"(?!0000)[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]{1,9})?Z",
            ts,
        ):
            return ts
        if re.fullmatch(
            r"(?!0000)[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]{1,6})?[+-][0-9]{2}:[0-9]{2}",
            ts,
        ):
            try:
                dt = datetime.fromisoformat(ts).astimezone(timezone.utc)
                if dt.microsecond:
                    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0").rstrip(".") + "Z"
                return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                pass
    return "1970-01-01T00:00:00Z"


def _clean_sha256(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.removeprefix("sha256:").strip().lower()
    return raw if _SHA256_HEX_RE.match(raw) else None


def _audio_ext_from_uri(uri: Any) -> str:
    if isinstance(uri, str):
        match = re.search(r"\.([a-z0-9]{1,16})$", uri.lower())
        if match:
            return match.group(1)
    return "wav"


def _sanitize_covenant_block(raw_cov: dict[str, Any]) -> dict[str, Any]:
    """Keep only export-safe covenant metadata; forbid raw covenant prose."""
    out: dict[str, Any] = {"content_included": False}
    for key in _COVENANT_SAFE_KEYS:
        if key not in raw_cov:
            continue
        val = raw_cov[key]
        if key == "withheld" and isinstance(val, list):
            clean_withheld = []
            for item in val:
                if not isinstance(item, dict):
                    continue
                entry: dict[str, Any] = {}
                if isinstance(item.get("rule"), str):
                    entry["rule"] = item["rule"]
                if isinstance(item.get("subject"), str):
                    entry["subject"] = item["subject"]
                if isinstance(item.get("count"), int) and not isinstance(item.get("count"), bool) and item["count"] >= 0:
                    entry["count"] = item["count"]
                clean_withheld.append(entry)
            out["withheld"] = clean_withheld
        elif key == "sha256":
            cleaned = _clean_sha256(val)
            if cleaned:
                out["sha256"] = cleaned
        else:
            out[key] = deepcopy(val)
    if "id" not in out or not isinstance(out["id"], str) or not out["id"].strip():
        out["id"] = "unspecified-covenant"
    return out


def _extract_private_entries(
    obj: Any,
    path: list[str],
    extracted: list[dict[str, Any]],
) -> Any:
    """Recursively strip private keys (e.g. _private_answers) into an isolated list."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if k in _PRIVATE_FIELD_NAMES:
                extracted.append({"path": [*path, k], "value": deepcopy(v)})
            else:
                cleaned[k] = _extract_private_entries(v, [*path, k], extracted)
        return cleaned
    if isinstance(obj, list):
        return [_extract_private_entries(item, [*path, str(i)], extracted) for i, item in enumerate(obj)]
    return deepcopy(obj)


def _restore_private_entries(root: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    for item in entries:
        path = item.get("path")
        if not isinstance(path, list) or not path:
            continue
        cur: Any = root
        ok = True
        for seg in path[:-1]:
            if isinstance(cur, dict):
                if seg not in cur:
                    cur[seg] = {}
                cur = cur[seg]
            elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
                cur = cur[int(seg)]
            else:
                ok = False
                break
        if ok and isinstance(cur, dict):
            cur[path[-1]] = deepcopy(item["value"])


def _offload_large_features(
    obj: Any,
    path: list[str],
    *,
    threshold_bytes: int,
    offloaded_records: list[dict[str, Any]],
    feature_blobs: dict[str, tuple[bytes, str, str]],
) -> Any:
    """Extract large DSP/spectral/similarity arrays or dicts into features/sha256/<hex>.json."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            child_path = [*path, k]
            if isinstance(v, (list, dict)):
                raw_bytes = json.dumps(v, sort_keys=True, separators=(",", ":")).encode("utf-8")
                should_offload = (
                    len(raw_bytes) >= threshold_bytes
                    and (
                        isinstance(v, list)
                        or k in _FEATURE_OFFLOAD_KEYS
                        or not any(isinstance(sub, (dict, list)) for sub in v.values())
                    )
                )
                if should_offload:
                    fsha = hashlib.sha256(raw_bytes).hexdigest()
                    fpath = f"features/sha256/{fsha}.json"
                    fkind = f"akousma.{k}"[:128]
                    feature_blobs[fsha] = (raw_bytes, "json", "application/json")
                    offloaded_records.append({
                        "json_path": child_path,
                        "sha256": fsha,
                        "path": fpath,
                        "mime": "application/json",
                        "kind": fkind,
                        "bytes": len(raw_bytes),
                    })
                    out[k] = {"$auditum_feature_ref": f"sha256:{fsha}", "path": fpath}
                    continue
            out[k] = _offload_large_features(
                v,
                child_path,
                threshold_bytes=threshold_bytes,
                offloaded_records=offloaded_records,
                feature_blobs=feature_blobs,
            )
        return out
    if isinstance(obj, list):
        return [
            _offload_large_features(
                item,
                [*path, str(i)],
                threshold_bytes=threshold_bytes,
                offloaded_records=offloaded_records,
                feature_blobs=feature_blobs,
            )
            for i, item in enumerate(obj)
        ]
    return deepcopy(obj)


def _restore_offloaded_features(
    root: dict[str, Any],
    offloaded_records: list[dict[str, Any]],
    payloads: dict[str, bytes],
) -> None:
    for item in offloaded_records:
        fpath = item.get("path")
        jpath = item.get("json_path")
        if not isinstance(fpath, str) or not isinstance(jpath, list) or not jpath:
            continue
        raw = payloads.get(fpath)
        if raw is None:
            continue
        value = json.loads(raw.decode("utf-8"))
        cur: Any = root
        ok = True
        for seg in jpath[:-1]:
            if isinstance(cur, dict) and seg in cur:
                cur = cur[seg]
            elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
                cur = cur[int(seg)]
            else:
                ok = False
                break
        if ok:
            last = jpath[-1]
            if isinstance(cur, dict):
                cur[last] = value
            elif isinstance(cur, list) and last.isdigit() and int(last) < len(cur):
                cur[int(last)] = value


def _extract_observation_tiers(record: dict[str, Any], namespace: str | None) -> list[dict[str, Any]]:
    listening = record.get("listening")
    if not isinstance(listening, dict):
        return []
    namespaces = [namespace] if namespace and namespace in listening else sorted(listening.keys())
    tiers: list[dict[str, Any]] = []
    for ns in namespaces:
        entry = listening.get(ns)
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
        events: list[dict[str, Any]] = []
        claims = payload.get("listening_claims") if isinstance(payload, dict) else None
        if isinstance(claims, dict):
            for cat, basis in _CLAIM_BASIS_MAP.items():
                items = claims.get(cat)
                if not isinstance(items, list):
                    continue
                for claim in items:
                    if isinstance(claim, dict) and isinstance(claim.get("statement"), str) and claim["statement"].strip():
                        ev: dict[str, Any] = {
                            "label": claim["statement"].strip()[:1024],
                            "basis": basis,
                        }
                        if isinstance(claim.get("confidence"), (int, float)) and not isinstance(claim["confidence"], bool):
                            if 0.0 <= float(claim["confidence"]) <= 1.0:
                                ev["confidence"] = float(claim["confidence"])
                        events.append(ev)
                    elif isinstance(claim, str) and claim.strip():
                        events.append({"label": claim.strip()[:1024], "basis": basis})
        if not events:
            summary = entry.get("summary")
            if isinstance(summary, str) and summary.strip():
                events.append({"label": summary.strip()[:1024], "basis": "observed"})
        tiers.append({"name": str(ns)[:128], "events": events})
    return tiers


def _detect_media_absence_from_record(record: dict[str, Any], default_authority: str) -> tuple[str, str]:
    """Infer Core (absence_kind, attributed_to) from an audio-less akousma record."""
    if record.get("record_kind") == "representation_record":
        return "non_audio", default_authority
    aud = record.get("auditum") if isinstance(record.get("auditum"), dict) else {}
    for ab in aud.get("honest_absences") or []:
        if not isinstance(ab, dict):
            continue
        kind = ab.get("kind")
        attr = ab.get("attributed_to") or default_authority
        if kind in {"refused", "not_retained", "unavailable", "forgotten"}:
            return str(kind), str(attr)
        if kind == "withheld":
            return "refused", str(attr)
    for dec in aud.get("route_decisions") or []:
        if isinstance(dec, dict) and dec.get("gate") in {"input", "capture"} and dec.get("outcome") in {
            "refuse",
            "withhold",
            "abstain",
            "pause",
            "defer",
        }:
            auth = (dec.get("authority") or {}).get("covenant_ref") or (dec.get("authority") or {}).get("actor")
            return "refused", str(auth or default_authority)
    return "not_retained", default_authority


def _split_overlay_sensitive_fields(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Recursively separate sensitive overlay location/private values from public layer JSON."""
    location_entries: list[dict[str, Any]] = []
    private_entries: list[dict[str, Any]] = []

    def _walk(obj: Any, path: list[str]) -> Any:
        if isinstance(obj, dict):
            cleaned: dict[str, Any] = {}
            extracted_value = False
            for key_field in ("key", "namespace"):
                key_name = obj.get(key_field)
                if isinstance(key_name, str) and "value" in obj:
                    if key_name in _LOCATION_FIELD_NAMES:
                        location_entries.append({"path": [*path, "value"], "value": deepcopy(obj["value"])})
                        extracted_value = True
                        break
                    if key_name in _PRIVATE_FIELD_NAMES:
                        private_entries.append({"path": [*path, "value"], "value": deepcopy(obj["value"])})
                        extracted_value = True
                        break
            for k, v in obj.items():
                if extracted_value and k == "value":
                    continue
                if k in _LOCATION_FIELD_NAMES:
                    location_entries.append({"path": [*path, k], "value": deepcopy(v)})
                elif k in _PRIVATE_FIELD_NAMES:
                    private_entries.append({"path": [*path, k], "value": deepcopy(v)})
                else:
                    cleaned[k] = _walk(v, [*path, k])
            return cleaned
        if isinstance(obj, list):
            return [_walk(item, [*path, str(i)]) for i, item in enumerate(obj)]
        return deepcopy(obj)

    sanitized = _walk(payload, [])
    return (sanitized if isinstance(sanitized, dict) else {}), location_entries, private_entries


def _prepare_overlay_disclosures(
    overlay: dict[str, Any],
    *,
    record_authority: str,
    fallback_created_at: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract sensitive overlay payload fields into Merkle-isolated owner_local disclosures."""
    raw_payload = overlay.get("payload") if isinstance(overlay.get("payload"), dict) else {}
    sanitized_payload, location_entries, private_entries = _split_overlay_sensitive_fields(raw_payload)
    overlay_created_at = _normalize_rfc3339(overlay.get("created_at") or fallback_created_at)
    overlay_disclosures: list[dict[str, Any]] = []
    overlay_bindings: list[dict[str, Any]] = []

    def _add_overlay_disc(
        category: str,
        target_field: str,
        entries_key: str,
        entries: list[dict[str, Any]],
    ) -> None:
        disc_obj: dict[str, Any] = {
            "schema": "auditum.disclosure/1",
            "audience": "owner_local",
            "category": category,
            "created_at": overlay_created_at,
            "payload": {
                "overlay_id": str(overlay["overlay_id"]),
                entries_key: entries,
            },
            "redaction_hint": {
                "absence_kind": "refused",
                "subject": target_field,
                "attributed_to": record_authority,
            },
        }
        d_hex = hashlib.sha256(canonicalize_bytes(disc_obj)).hexdigest()
        overlay_disclosures.append(disc_obj)
        overlay_bindings.append({
            "disclosure_id": f"sha256:{d_hex}",
            "category": category,
            "audience": "owner_local",
            "target_field": target_field,
        })

    if location_entries:
        _add_overlay_disc("location", "overlay.location", "location_entries", location_entries)
    if private_entries:
        _add_overlay_disc("private_note", "overlay.private_entries", "private_entries", private_entries)

    return sanitized_payload, overlay_disclosures, overlay_bindings


def _build_overlay_annotation_layer(
    overlay: dict[str, Any],
    *,
    genesis_id: str,
    parent_ids: list[str],
    record_authority: str = "earworm",
    prepared: tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    kind = overlay["kind"]
    annot_type_map = {
        "summary_rename": "curatorial",
        "evaluation": "evaluation",
        "relation": "relation",
        "annotation": "curatorial",
        "lineage_attestation": "attestation",
        "relisten": "other",
    }
    if prepared is None:
        sanitized_payload, overlay_disclosures, overlay_bindings = _prepare_overlay_disclosures(
            overlay,
            record_authority=record_authority,
            fallback_created_at=_normalize_rfc3339(overlay.get("created_at")),
        )
    else:
        sanitized_payload, overlay_disclosures, overlay_bindings = prepared

    ext_overlay: dict[str, Any] = {
        "overlay_id": overlay["overlay_id"],
        "overlay_kind": kind,
        "target_akousma_id": overlay["target_akousma_id"],
        "target_record_sha256": overlay["target_record_sha256"],
        "parent_overlay_ids": list(overlay.get("parent_overlay_ids") or []),
        "payload": sanitized_payload,
    }
    if overlay_bindings:
        ext_overlay["disclosure_bindings"] = overlay_bindings

    layer: dict[str, Any] = {
        "schema": "auditum.layer/1",
        "kind": "annotation",
        "parent_ids": list(parent_ids),
        "created_at": _normalize_rfc3339(overlay.get("created_at")),
        "target_layer_ids": [genesis_id],
        "annotation_type": annot_type_map.get(kind, "other"),
        "actor": {"type": "human", "id": str(overlay.get("actor") or "operator")},
        "ext": {
            AUDITUM_AKOUSMA_PROFILE_ID: ext_overlay,
        },
    }
    if kind == "summary_rename" and isinstance(sanitized_payload.get("summary"), str):
        layer["title"] = sanitized_payload["summary"][:512]
    if isinstance(overlay.get("reason"), str) and overlay["reason"].strip():
        layer["note"] = overlay["reason"].strip()[:8192]
    if kind == "relation":
        rels = sanitized_payload.get("relations") if isinstance(sanitized_payload.get("relations"), list) else (
            [sanitized_payload["relation"]] if isinstance(sanitized_payload.get("relation"), dict) else (
                [sanitized_payload] if isinstance(sanitized_payload, dict) and "type" in sanitized_payload else []
            )
        )
        mapped_rels = []
        for rel in rels:
            if not isinstance(rel, dict) or not rel.get("type"):
                continue
            item: dict[str, Any] = {"relation_type": str(rel["type"])[:128]}
            if isinstance(rel.get("target_akousma_id"), str) and rel["target_akousma_id"]:
                item["target_logical_id"] = f"{_AKOUSMA_URN_PREFIX}{rel['target_akousma_id']}"
            if isinstance(rel.get("note"), str) and rel["note"]:
                item["note"] = rel["note"][:2048]
            mapped_rels.append(item)
        if mapped_rels:
            layer["relations"] = mapped_rels
    return layer, overlay_disclosures


def akousma_to_auditum(
    record: dict[str, Any],
    *,
    store: Any | None = None,
    output_path: Path | str | None = None,
    target_projection: str = "full",
    include_audio: bool = True,
    offload_features: bool = True,
    feature_offload_threshold_bytes: int = FEATURE_OFFLOAD_THRESHOLD_BYTES,
    media_status: str | None = None,
    external_resolvers: list[str] | None = None,
    media_release_audience: str | None = None,
    media_release_authority: str | None = None,
    media_release_basis: str | None = None,
    strip_audiences: list[str] | None = None,
    authority: str | None = None,
    overlays: list[dict[str, Any]] | None = None,
    include_markdown: bool = True,
    overwrite: bool = False,
    signing_private_key: bytes | None = None,
    signer_label: str | None = None,
) -> Path | bytes:
    """Convert an akousma record (v1.0-v1.9) into a verified auditum/1 archive or .auditum.d/ bundle.

    Returns packed `.auditum` bytes when `output_path` is None, or `Path(output_path)` otherwise.
    """
    if not isinstance(record, dict) or not record.get("akousma_id"):
        raise ValueError("akousma_to_auditum: record must be a dict carrying akousma_id")
    if target_projection not in ("full", "thin", "redacted", "absent"):
        raise ValueError(f"akousma_to_auditum: invalid target_projection {target_projection!r}")

    legacy_sha256 = canonical_legacy_sha256(record)
    created_at = _normalize_rfc3339(record.get("created_at"))
    prov = record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
    originating_app = str(prov.get("originating_app") or "earworm")
    raw_cov = record.get("covenant") if isinstance(record.get("covenant"), dict) else None
    merged_cov = retained_covenant(record)
    record_authority = str(
        (raw_cov.get("id") if raw_cov and raw_cov.get("id") else None)
        or (merged_cov.get("id") if merged_cov and merged_cov.get("id") else None)
        or originating_app
    )
    gov_authority = str(authority or record_authority)

    # 1. Isolate sensitive fields into Merkle-isolated disclosures
    disclosures_to_write: list[dict[str, Any]] = []
    disclosure_bindings: list[dict[str, Any]] = []

    def _add_disclosure(audience: str, category: str, target_field: str, payload: dict[str, Any]) -> None:
        disc_obj: dict[str, Any] = {
            "schema": "auditum.disclosure/1",
            "audience": audience,
            "category": category,
            "created_at": created_at,
            "payload": payload,
            "redaction_hint": {
                "absence_kind": "refused" if category in ("location", "identity", "private_note") else "unavailable",
                "subject": target_field,
                "attributed_to": record_authority,
            },
        }
        d_hex = hashlib.sha256(canonicalize_bytes(disc_obj)).hexdigest()
        disclosures_to_write.append(disc_obj)
        disclosure_bindings.append({
            "disclosure_id": f"sha256:{d_hex}",
            "category": category,
            "audience": audience,
            "target_field": target_field,
        })

    if isinstance(record.get("location"), dict):
        _add_disclosure("owner_local", "location", "location", {"location": deepcopy(record["location"])})

    # Extract private keys (_private_answers, private_note, etc.) from listening/annotations/extensions/top-level
    private_entries: list[dict[str, Any]] = []
    clean_listening = _extract_private_entries(record.get("listening") or {}, ["listening"], private_entries)
    clean_annotations = _extract_private_entries(record.get("annotations") or {}, ["annotations"], private_entries)
    clean_extensions = _extract_private_entries(record.get("extensions") or {}, ["extensions"], private_entries)
    extra_top: dict[str, Any] = {}
    for k, v in record.items():
        if k not in _KNOWN_RECORD_KEYS:
            if k in _PRIVATE_FIELD_NAMES:
                private_entries.append({"path": [k], "value": deepcopy(v)})
            else:
                extra_top[k] = _extract_private_entries(v, [k], private_entries)

    if private_entries:
        _add_disclosure(
            "owner_local",
            "private_note",
            "private_entries",
            {"private_entries": private_entries},
        )

    # 2. Offload heavy DSP / spectral / similarity arrays into features/sha256/<hex>.json
    offloaded_records: list[dict[str, Any]] = []
    feature_blobs: dict[str, tuple[bytes, str, str]] = {}
    if offload_features:
        clean_listening = _offload_large_features(
            clean_listening,
            ["listening"],
            threshold_bytes=feature_offload_threshold_bytes,
            offloaded_records=offloaded_records,
            feature_blobs=feature_blobs,
        )
        clean_extensions = _offload_large_features(
            clean_extensions,
            ["extensions"],
            threshold_bytes=feature_offload_threshold_bytes,
            offloaded_records=offloaded_records,
            feature_blobs=feature_blobs,
        )

    # 3. Resolve audio and build 5-state MediaEntry + export-safe audio_meta
    audio = record.get("audio") if isinstance(record.get("audio"), dict) else None
    audio_meta: dict[str, Any] | None = None
    media_entries: list[dict[str, Any]] = []
    media_files: list[tuple[str, bytes, str, str]] = []
    media_absence: dict[str, Any] | None = None
    embedded_media_sha: str | None = None

    if audio is not None:
        audio_ext = _audio_ext_from_uri(audio.get("uri"))
        audio_mime = _MIME_BY_EXT.get(audio_ext, "application/octet-stream")
        audio_meta = {"asset_id": str(audio["asset_id"]), "media_ref_id": "m0", "ext": audio_ext}
        for key in ("type", "content_hash", "duration_seconds", "sample_rate", "channels", "provenance_id"):
            if key in audio and audio[key] is not None:
                audio_meta[key] = deepcopy(audio[key])
        if isinstance(audio.get("uri"), str) and audio["uri"]:
            _add_disclosure("owner_local", "other", "audio.uri", {"audio_uri": audio["uri"]})

        resolved_bytes: bytes | None = None
        if store is not None and isinstance(audio.get("uri"), str) and audio["uri"].startswith("akousmata://objects/"):
            resolved_path = store.resolve_uri(audio["uri"], content_hash=audio.get("content_hash"))
            if resolved_path is not None and resolved_path.is_file():
                resolved_bytes = resolved_path.read_bytes()

        declared_sha = _clean_sha256(audio.get("content_hash"))
        if resolved_bytes is not None:
            actual_sha = hashlib.sha256(resolved_bytes).hexdigest()
        else:
            actual_sha = declared_sha

        duration_ms = (
            float(audio["duration_seconds"]) * 1000.0
            if isinstance(audio.get("duration_seconds"), (int, float))
            and not isinstance(audio.get("duration_seconds"), bool)
            and float(audio["duration_seconds"]) >= 0
            else None
        )

        effective_status = media_status
        if effective_status is None:
            if target_projection == "thin":
                effective_status = "external"
            elif target_projection == "absent" or not include_audio:
                effective_status = "withheld" if (prov.get("consent_status") == "restricted" or raw_cov) else "absent"
            elif resolved_bytes is not None:
                effective_status = "embedded"
            else:
                effective_status = "withheld" if prov.get("consent_status") == "restricted" else "absent"

        if effective_status == "ephemeral_local":
            media_entries.append({
                "id": "m0",
                "status": "ephemeral_local",
                "absence_kind": "not_retained",
                "attributed_to": record_authority,
            })
        elif effective_status == "embedded" and resolved_bytes is not None and target_projection != "absent":
            media_files.append(("m0", resolved_bytes, audio_ext, audio_mime))
            embedded_media_sha = actual_sha
        elif effective_status == "external":
            if not actual_sha:
                raise ValueError("akousma_to_auditum: external/thin media requires a valid 64-hex SHA-256 content_hash")
            resolvers = list(external_resolvers) if external_resolvers else [f"cas:sha256:{actual_sha}"]
            ext_entry: dict[str, Any] = {
                "id": "m0",
                "status": "external",
                "sha256": actual_sha,
                "bytes": len(resolved_bytes) if resolved_bytes is not None else 0,
                "mime": audio_mime,
                "resolvers": resolvers,
            }
            if duration_ms is not None:
                ext_entry["duration_ms"] = duration_ms
            if isinstance(audio.get("sample_rate"), (int, float)) and not isinstance(audio["sample_rate"], bool) and audio["sample_rate"] > 0:
                ext_entry["sample_rate_hz"] = audio["sample_rate"]
            if isinstance(audio.get("channels"), int) and not isinstance(audio["channels"], bool) and audio["channels"] >= 1:
                ext_entry["channels"] = audio["channels"]
            media_entries.append(ext_entry)
        else:
            ak = "refused" if (not include_audio or prov.get("consent_status") == "restricted") else "unavailable"
            abs_entry: dict[str, Any] = {
                "id": "m0",
                "status": "withheld" if (effective_status == "withheld" or ak == "refused") else "absent",
                "absence_kind": ak,
                "attributed_to": record_authority,
            }
            if duration_ms is not None:
                abs_entry["duration_ms"] = duration_ms
            media_entries.append(abs_entry)
            media_absence = {"absence_kind": ak, "attributed_to": record_authority}
    else:
        ak, attr = _detect_media_absence_from_record(record, record_authority)
        media_absence = {"absence_kind": ak, "attributed_to": attr}
        if record.get("record_kind") == "representation_record" or ak != "refused":
            media_entries.append({
                "id": "m0",
                "status": "absent",
                "absence_kind": ak,
                "attributed_to": attr,
            })

    # 4. Build and validate the org.sonicfieldlabs.akousma/1 extension payload
    profile_payload: dict[str, Any] = {
        "profile": AUDITUM_AKOUSMA_PROFILE_ID,
        "akousma_id": str(record["akousma_id"]),
        "schema_version": str(record.get("schema_version") or "1.6.0"),
        "created_at": str(record.get("created_at") or created_at),
        "provenance": deepcopy(prov),
        "lineage": deepcopy(record.get("lineage") or {"parent_akousma_ids": []}),
        "listening": clean_listening,
        "tags": list(record.get("tags") or []),
        "annotations": clean_annotations,
        "extensions": clean_extensions,
        "legacy_source_sha256": legacy_sha256,
    }
    if isinstance(record.get("session_id"), str) and record["session_id"]:
        profile_payload["session_id"] = record["session_id"]
    if isinstance(record.get("record_kind"), str) and record["record_kind"]:
        profile_payload["record_kind"] = record["record_kind"]
    if isinstance(record.get("subject"), str) and record["subject"]:
        profile_payload["subject"] = record["subject"]
    if isinstance(record.get("summary"), str):
        profile_payload["summary"] = record["summary"]
    if audio_meta is not None:
        profile_payload["audio_meta"] = audio_meta
    if isinstance(record.get("capture"), dict):
        profile_payload["capture"] = deepcopy(record["capture"])
    if raw_cov is not None:
        profile_payload["covenant"] = _sanitize_covenant_block(raw_cov)
    if isinstance(record.get("auditum"), dict):
        profile_payload["auditum"] = deepcopy(record["auditum"])
    if offloaded_records:
        profile_payload["offloaded_features"] = offloaded_records
    if disclosure_bindings:
        profile_payload["disclosure_bindings"] = disclosure_bindings
    if extra_top:
        profile_payload["extra_top_level"] = extra_top

    profile_errors = validate_auditum_akousma_profile(profile_payload)
    if profile_errors:
        raise ValueError("Invalid org.sonicfieldlabs.akousma/1 profile payload: " + "; ".join(profile_errors))

    # 5. Assemble the auditum/1 bundle in a clean temporary workspace
    subject = str(
        record.get("subject")
        or record.get("summary")
        or f"Akousma encounter {record['akousma_id']}"
    )[:2048]
    capture_apparatus: dict[str, Any] | None = None
    cap_dict: dict[str, Any] = {}
    if isinstance(prov.get("device"), str) and prov["device"]:
        cap_dict["device"] = prov["device"][:256]
    if audio and isinstance(audio.get("sample_rate"), (int, float)) and not isinstance(audio["sample_rate"], bool) and audio["sample_rate"] > 0:
        cap_dict["sample_rate_hz"] = audio["sample_rate"]
    if audio and isinstance(audio.get("channels"), int) and not isinstance(audio["channels"], bool) and audio["channels"] >= 1:
        cap_dict["channels"] = audio["channels"]
    if isinstance(prov.get("capture_conditions"), str) and prov["capture_conditions"]:
        cap_dict["notes"] = prov["capture_conditions"][:2048]
    if cap_dict:
        capture_apparatus = cap_dict

    profiles = [AUDITUM_CORE_PROFILE_ID, AUDITUM_GOVERNANCE_PROFILE_ID, AUDITUM_AKOUSMA_PROFILE_ID]
    logical_ids = [f"{_AKOUSMA_URN_PREFIX}{record['akousma_id']}"]

    # Pre-sort overlays in causal topological order and isolate any sensitive overlay fields
    from . import _topo_sort_overlays

    ordered_overlays = _topo_sort_overlays(list(overlays)) if overlays else []
    prepared_overlays = [
        (
            ov,
            _prepare_overlay_disclosures(
                ov,
                record_authority=record_authority,
                fallback_created_at=created_at,
            ),
        )
        for ov in ordered_overlays
    ]
    all_planned_disclosures = [
        *disclosures_to_write,
        *(disc for _, (_, ov_discs, _) in prepared_overlays for disc in ov_discs),
    ]

    # Determine whether disclosures (genesis or overlay) must be stripped for target_projection
    effective_strip_audiences = set(strip_audiences or [])
    if target_projection in ("redacted", "absent") and not effective_strip_audiences:
        effective_strip_audiences.add("owner_local")
    should_strip_disclosures = bool(
        all_planned_disclosures
        and (
            target_projection == "absent"
            or any(d["audience"] in effective_strip_audiences for d in all_planned_disclosures)
        )
    )

    # Initial projection while assembling the full DAG before any projection_receipt step
    initial_projection = (
        "thin"
        if target_projection == "thin"
        else ("absent" if (target_projection == "absent" and not all_planned_disclosures and not media_files) else "full")
    )

    with tempfile.TemporaryDirectory(prefix="akousma-auditum-") as tmp_str:
        work_dir = Path(tmp_str) / "record.auditum.d"
        _, manifest, genesis_id = auditum.init_bundle(
            work_dir,
            subject=subject,
            created_at=created_at,
            occurred_at=_normalize_rfc3339(prov.get("created_at") or created_at),
            projection=initial_projection,
            profiles=profiles,
            logical_ids=logical_ids,
            media_entries=media_entries,
            media_files=media_files or None,
            media_absence=media_absence if not media_files else None,
            capture_apparatus=capture_apparatus,
            disclosures=disclosures_to_write or None,
            ext={AUDITUM_AKOUSMA_PROFILE_ID: profile_payload},
            include_markdown=include_markdown,
            overwrite=True,
        )

        # Patch legacy_digests onto genesis encounter layer (recomputing its canonical hash cleanly)
        # so the genesis layer directly carries Rule 7 legacy_digests[]!
        gen_hex = genesis_id.removeprefix("sha256:")
        gen_path = work_dir / "layers" / "sha256" / f"{gen_hex}.json"
        gen_obj = json.loads(gen_path.read_text(encoding="utf-8"))
        gen_obj["legacy_digests"] = [
            {
                "alg": "sha256",
                "digest": legacy_sha256,
                "canonicalization": LEGACY_CANONICALIZATION,
            },
            {
                "alg": "sha256",
                "digest": sha256_jcs_hex(record),
                "canonicalization": "rfc8785-jcs",
            },
        ]
        new_gen_bytes = canonicalize_bytes(gen_obj)
        new_gen_hex = hashlib.sha256(new_gen_bytes).hexdigest()
        genesis_id = f"sha256:{new_gen_hex}"
        gen_path.unlink()
        new_gen_path = work_dir / "layers" / "sha256" / f"{new_gen_hex}.json"
        new_gen_path.write_bytes(new_gen_bytes)
        os.chmod(new_gen_path, 0o644)

        # Enrich embedded media entry with duration/sample_rate/channels when available
        if media_files and audio:
            for m_item in manifest["media"]:
                if m_item["id"] == "m0" and m_item["status"] == "embedded":
                    if isinstance(audio.get("duration_seconds"), (int, float)) and not isinstance(audio["duration_seconds"], bool) and audio["duration_seconds"] >= 0:
                        m_item["duration_ms"] = float(audio["duration_seconds"]) * 1000.0
                    if isinstance(audio.get("sample_rate"), (int, float)) and not isinstance(audio["sample_rate"], bool) and audio["sample_rate"] > 0:
                        m_item["sample_rate_hz"] = audio["sample_rate"]
                    if isinstance(audio.get("channels"), int) and not isinstance(audio["channels"], bool) and audio["channels"] >= 1:
                        m_item["channels"] = audio["channels"]

        manifest["genesis_id"] = genesis_id
        manifest["head_ids"] = [genesis_id]
        from auditum.dag import _sync_bundle_metadata
        manifest = _sync_bundle_metadata(work_dir, manifest, include_markdown=include_markdown)

        if signing_private_key is not None:
            sig_rel, _, sig_bytes = auditum.sign_layer_bytes(
                new_gen_bytes,
                signing_private_key,
                signed_at=created_at,
                signer_label=signer_label,
                purpose="authorship",
            )
            spath = work_dir / sig_rel
            spath.parent.mkdir(parents=True, exist_ok=True)
            spath.write_bytes(sig_bytes)
            os.chmod(spath, 0o644)
            manifest = _sync_bundle_metadata(work_dir, manifest, include_markdown=include_markdown)

        # 6. Append Core observation layer(s) (carrying feature_refs for any offloaded DSP blobs)
        aud_block = record.get("auditum") if isinstance(record.get("auditum"), dict) else {}
        listenings = aud_block.get("listenings") if isinstance(aud_block.get("listenings"), list) else []
        listening_id_to_layer: dict[str, str] = {}
        feature_refs_for_obs = [
            {
                "sha256": item["sha256"],
                "mime": item["mime"],
                "kind": item["kind"],
                "path": item["path"],
            }
            for item in offloaded_records
        ]
        features_to_attach = [
            (blob_bytes, blob_ext, blob_mime)
            for blob_bytes, blob_ext, blob_mime in feature_blobs.values()
        ]
        attached_features = False

        if listenings:
            for item in listenings:
                if not isinstance(item, dict):
                    continue
                ltype = _LISTENER_TYPE_MAP.get(str(item.get("listener_type") or "other"), "model")
                obs_layer: dict[str, Any] = {
                    "kind": "observation",
                    "listener": {
                        "type": ltype,
                        "id": str(item.get("listener_id") or "unknown")[:512],
                    },
                    "time_basis": "unanchored",
                    "tiers": _extract_observation_tiers(record, item.get("report_namespace")),
                }
                if media_entries or media_files:
                    obs_layer["media_ref"] = "m0"
                if isinstance(item.get("note"), str) and item["note"].strip():
                    obs_layer["summary"] = item["note"].strip()[:8192]
                if not attached_features and feature_refs_for_obs:
                    obs_layer["feature_refs"] = feature_refs_for_obs
                obs_id, manifest = auditum.append_layer(
                    work_dir,
                    obs_layer,
                    parent_ids=[genesis_id],
                    created_at=_normalize_rfc3339(item.get("created_at") or created_at),
                    features=features_to_attach if (not attached_features and features_to_attach) else None,
                    signing_private_key=signing_private_key,
                    signer_label=signer_label,
                    signature_purpose="authorship" if signing_private_key else None,
                    include_markdown=include_markdown,
                )
                attached_features = True
                if isinstance(item.get("listening_id"), str):
                    listening_id_to_layer[item["listening_id"]] = obs_id
        elif clean_listening or feature_refs_for_obs:
            obs_layer = {
                "kind": "observation",
                "listener": {
                    "type": "model" if originating_app != "akousmata" else "human",
                    "id": originating_app[:512],
                },
                "time_basis": "unanchored",
                "tiers": _extract_observation_tiers(record, None),
            }
            if media_entries or media_files:
                obs_layer["media_ref"] = "m0"
            if isinstance(record.get("summary"), str) and record["summary"].strip():
                obs_layer["summary"] = record["summary"].strip()[:8192]
            if feature_refs_for_obs:
                obs_layer["feature_refs"] = feature_refs_for_obs
            _, manifest = auditum.append_layer(
                work_dir,
                obs_layer,
                parent_ids=[genesis_id],
                created_at=created_at,
                features=features_to_attach or None,
                signing_private_key=signing_private_key,
                signer_label=signer_label,
                signature_purpose="authorship" if signing_private_key else None,
                include_markdown=include_markdown,
            )
            attached_features = True

        # 7. Append Core dispute layer(s)
        for dis in aud_block.get("disagreements") or []:
            if not isinstance(dis, dict):
                continue
            targets = [
                listening_id_to_layer[lid]
                for lid in (dis.get("listening_ids") or [])
                if lid in listening_id_to_layer
            ]
            if not targets:
                targets = [genesis_id]
            d_status = _DISAGREEMENT_STATUS_MAP.get(str(dis.get("status") or "preserved"), "open")
            positions = dis.get("positions") if isinstance(dis.get("positions"), list) else []
            note_parts = [
                f"{p.get('listening_id')}: {p.get('statement')}"
                for p in positions
                if isinstance(p, dict) and p.get("statement")
            ]
            dispute_layer: dict[str, Any] = {
                "kind": "dispute",
                "target_layer_ids": sorted(set(targets)),
                "status": d_status,
                "actor": {"type": "ensemble", "id": originating_app[:512]},
                "subject": str(dis.get("subject") or "listening disagreement")[:512],
                "note": ("; ".join(note_parts) or str(dis.get("subject") or "preserved disagreement"))[:8192],
            }
            if d_status == "resolved":
                rnote = dis.get("resolution_note")
                dispute_layer["resolution_note"] = str(rnote if isinstance(rnote, str) and rnote.strip() else "resolved")[:8192]
            _, manifest = auditum.append_layer(
                work_dir,
                dispute_layer,
                parent_ids=sorted(set(targets)),
                created_at=created_at,
                signing_private_key=signing_private_key,
                signer_label=signer_label,
                signature_purpose="attestation" if signing_private_key else None,
                include_markdown=include_markdown,
            )

        # 8. Append governance policy_ref (covenant, content_included: false) and/or refusal
        if raw_cov is not None or merged_cov:
            cov_source = _sanitize_covenant_block(raw_cov or merged_cov)
            cov_sha = cov_source.get("sha256") or hashlib.sha256(canonicalize_bytes(cov_source)).hexdigest()
            rules = list(cov_source.get("rules_applied") or [])
            if blocks_untyped_prose(merged_cov) and "no-untyped-prose" not in rules:
                rules.append("no-untyped-prose")
            withheld_absences = [
                {
                    "absence_kind": "refused",
                    "subject": str(w.get("subject") or w.get("rule") or "withheld_facet")[:256],
                    "attributed_to": str(cov_source["id"])[:512],
                }
                for w in (cov_source.get("withheld") or [])
                if isinstance(w, dict)
            ]
            policy_layer: dict[str, Any] = {
                "kind": "governance",
                "subtype": "policy_ref",
                "authority": str(cov_source["id"])[:512],
                "policy_id": str(cov_source["id"])[:256],
                "policy_sha256": cov_sha,
                "content_included": False,
            }
            if rules:
                policy_layer["rules_applied"] = [str(r)[:256] for r in rules]
            if withheld_absences:
                policy_layer["withheld"] = withheld_absences
            _, manifest = auditum.append_layer(
                work_dir,
                policy_layer,
                parent_ids=sorted(manifest["head_ids"]),
                created_at=created_at,
                signing_private_key=signing_private_key,
                signer_label=signer_label,
                signature_purpose="governance" if signing_private_key else None,
                include_markdown=include_markdown,
            )

        # Pre-capture refusal governance layer for decision-only stop records
        if audio is None:
            for dec in aud_block.get("route_decisions") or []:
                if isinstance(dec, dict) and dec.get("gate") in {"input", "capture"} and dec.get("outcome") in {
                    "refuse",
                    "withhold",
                    "abstain",
                    "pause",
                    "defer",
                }:
                    dec_auth = (dec.get("authority") or {}).get("covenant_ref") or (dec.get("authority") or {}).get("actor") or gov_authority
                    refusal_layer: dict[str, Any] = {
                        "kind": "governance",
                        "subtype": "refusal",
                        "authority": str(dec_auth)[:512],
                        "absence_kind": "refused",
                        "attributed_to": str(dec_auth)[:512],
                        "reason": str(dec.get("reason") or "Capture refused by gate")[:2048],
                        "content_included": False,
                    }
                    _, manifest = auditum.append_layer(
                        work_dir,
                        refusal_layer,
                        parent_ids=sorted(manifest["head_ids"]),
                        created_at=_normalize_rfc3339(dec.get("decided_at") or created_at),
                        signing_private_key=signing_private_key,
                        signer_label=signer_label,
                        signature_purpose="governance" if signing_private_key else None,
                        include_markdown=include_markdown,
                    )
                    break

        # Optional decoupled media_release layer (required if non-local projection keeps embedded audio)
        if embedded_media_sha and (media_release_audience or media_release_authority):
            rel_auth = str(media_release_authority or gov_authority)[:512]
            rel_layer: dict[str, Any] = {
                "kind": "governance",
                "subtype": "media_release",
                "authority": rel_auth,
                "media_releases": [{
                    "media_sha256": embedded_media_sha,
                    "genesis_id": genesis_id,
                    "audience": str(media_release_audience or "public")[:256],
                    "authorized_by": rel_auth,
                    "basis": str(media_release_basis or "explicit-export-grant")[:512],
                    "revoked": False,
                }],
            }
            _, manifest = auditum.append_layer(
                work_dir,
                rel_layer,
                parent_ids=sorted(manifest["head_ids"]),
                created_at=created_at,
                signing_private_key=signing_private_key,
                signer_label=signer_label,
                signature_purpose="governance" if signing_private_key else None,
                include_markdown=include_markdown,
            )

        # 9. Append any append-only overlays as annotation layers (keeping genesis untouched and
        #    sensitive overlay fields Merkle-isolated inside disclosures/sha256/<hex>.json)
        for overlay, prepared in prepared_overlays:
            ann_layer, overlay_disclosures = _build_overlay_annotation_layer(
                overlay,
                genesis_id=genesis_id,
                parent_ids=sorted(manifest["head_ids"]),
                record_authority=record_authority,
                prepared=prepared,
            )
            _, manifest = auditum.append_layer(
                work_dir,
                ann_layer,
                parent_ids=sorted(manifest["head_ids"]),
                created_at=_normalize_rfc3339(overlay.get("created_at") or created_at),
                disclosures=overlay_disclosures or None,
                signing_private_key=signing_private_key,
                signer_label=signer_label,
                signature_purpose="attestation" if signing_private_key else None,
                include_markdown=include_markdown,
            )

        # 10. Apply redacted / absent projection receipt cleanly while preserving ancestor layer hashes
        if target_projection == "redacted" or should_strip_disclosures:
            stripped_disc_ids: list[str] = []
            disc_dir = work_dir / "disclosures" / "sha256"
            if disc_dir.is_dir():
                for dfile in sorted(disc_dir.glob("*.json")):
                    dobj = json.loads(dfile.read_text(encoding="utf-8"))
                    if target_projection == "absent" or dobj.get("audience") in effective_strip_audiences:
                        stripped_disc_ids.append(f"sha256:{dfile.stem}")
                        dfile.unlink()
                if not any(disc_dir.iterdir()):
                    disc_dir.rmdir()
                    if (work_dir / "disclosures").is_dir() and not any((work_dir / "disclosures").iterdir()):
                        (work_dir / "disclosures").rmdir()

            absences = [
                {
                    "absence_kind": "unavailable",
                    "subject": f"disclosure:{did}",
                    "attributed_to": gov_authority,
                }
                for did in sorted(stripped_disc_ids)
            ]
            manifest["projection"] = target_projection
            manifest = _sync_bundle_metadata(work_dir, manifest, include_markdown=False)
            receipt_layer: dict[str, Any] = {
                "kind": "governance",
                "subtype": "projection_receipt",
                "authority": gov_authority,
                "target_projection": target_projection,
                "stripped_disclosure_ids": sorted(stripped_disc_ids),
                "stripped_media_sha256": [],
                "absences": absences,
            }
            _, manifest = auditum.append_layer.__wrapped__(
                work_dir,
                receipt_layer,
                parent_ids=sorted(manifest["head_ids"]),
                created_at=created_at,
                signing_private_key=signing_private_key,
                signer_label=signer_label,
                signature_purpose="governance" if signing_private_key else None,
                include_markdown=include_markdown,
            )

        # 11. Verify fail-closed before emitting bytes or writing output
        report = auditum.verify(work_dir, verify_signatures=bool(signing_private_key))
        report.raise_if_invalid()

        if output_path is None:
            packed_tmp = Path(tmp_str) / "out.auditum"
            auditum.pack(work_dir, packed_tmp, overwrite=True, verify_signatures=bool(signing_private_key))
            return packed_tmp.read_bytes()

        dst = Path(output_path)
        if dst.suffix == ".auditum":
            return auditum.pack(work_dir, dst, overwrite=overwrite, verify_signatures=bool(signing_private_key))

        if dst.exists():
            if not overwrite:
                raise FileExistsError(f"Destination bundle already exists: {dst}")
            shutil.rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(work_dir, dst, symlinks=False)
        return dst


def _open_container_any(
    source: Path | str | bytes,
    *,
    verify_signatures: bool = False,
    registry: dict[str, Any] | None = None,
) -> tuple[auditum.VerificationReport, auditum.ContainerData, str | None]:
    """Load and verify a .auditum path, .auditum.d/ path, or raw .auditum bytes."""
    if isinstance(source, bytes):
        archive_sha256 = hashlib.sha256(source).hexdigest()
        with tempfile.TemporaryDirectory(prefix="akousma-auditum-read-") as tmp_str:
            tmp_file = Path(tmp_str) / "input.auditum"
            tmp_file.write_bytes(source)
            report = auditum.verify(tmp_file, verify_signatures=verify_signatures, registry=registry)
            if not report.ok:
                first = report.errors[0]
                raise ValueError(f"Invalid Auditum archive [{first.code}]: {first.message}")
            container = load_container(tmp_file)
            return report, container, archive_sha256

    src_path = Path(source)
    archive_sha256 = hashlib.sha256(src_path.read_bytes()).hexdigest() if src_path.is_file() else None
    report = auditum.verify(src_path, verify_signatures=verify_signatures, registry=registry)
    if not report.ok:
        first = report.errors[0]
        raise ValueError(f"Invalid Auditum archive [{first.code}]: {first.message}")
    container = load_container(src_path)
    return report, container, archive_sha256


def _extract_layers_and_disclosures(
    container: auditum.ContainerData,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    layers: dict[str, dict[str, Any]] = {}
    disclosures: dict[str, dict[str, Any]] = {}
    for rel_path, raw in container.payloads.items():
        lm = _LAYER_PATH_RE.match(rel_path)
        if lm:
            _, obj = verify_canonical_jcs(raw, path=rel_path)
            layers[f"sha256:{lm.group(1)}"] = obj
            continue
        dm = _DISCLOSURE_PATH_RE.match(rel_path)
        if dm:
            _, obj = verify_canonical_jcs(raw, path=rel_path)
            disclosures[f"sha256:{dm.group(1)}"] = obj
    return layers, disclosures


def _extract_overlays_from_layers(
    layers: dict[str, dict[str, Any]],
    disclosures: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Extract and rehydrate org.sonicfieldlabs.akousma/1 overlay annotations in DAG order."""
    from auditum.graph import topological

    from . import OVERLAY_CONTRACT, _topo_sort_overlays

    extracted: list[dict[str, Any]] = []
    for lid in topological(layers):
        layer = layers[lid]
        if layer.get("kind") != "annotation":
            continue
        ext = layer.get("ext")
        if not isinstance(ext, dict):
            continue
        ov_ext = ext.get(AUDITUM_AKOUSMA_PROFILE_ID)
        if not isinstance(ov_ext, dict) or "overlay_id" not in ov_ext or "overlay_kind" not in ov_ext:
            continue
        payload = deepcopy(ov_ext.get("payload") if isinstance(ov_ext.get("payload"), dict) else {})
        for binding in ov_ext.get("disclosure_bindings") or []:
            if not isinstance(binding, dict):
                continue
            did = binding.get("disclosure_id")
            disc = disclosures.get(did)
            if disc is None:
                continue
            dpayload = disc.get("payload") or {}
            if isinstance(dpayload.get("location_entries"), list):
                _restore_private_entries(payload, dpayload["location_entries"])
            if isinstance(dpayload.get("private_entries"), list):
                _restore_private_entries(payload, dpayload["private_entries"])
        actor_obj = layer.get("actor") if isinstance(layer.get("actor"), dict) else {}
        ov_out: dict[str, Any] = {
            "overlay_id": str(ov_ext["overlay_id"]),
            "contract": OVERLAY_CONTRACT,
            "target_akousma_id": str(ov_ext.get("target_akousma_id") or ""),
            "target_record_sha256": str(ov_ext.get("target_record_sha256") or ""),
            "parent_overlay_ids": list(ov_ext.get("parent_overlay_ids") or []),
            "kind": str(ov_ext["overlay_kind"]),
            "created_at": str(layer.get("created_at") or "1970-01-01T00:00:00Z"),
            "actor": str(actor_obj.get("id") or "operator"),
            "payload": payload,
        }
        if isinstance(layer.get("note"), str) and layer["note"]:
            ov_out["reason"] = layer["note"]
        extracted.append(ov_out)
    return _topo_sort_overlays(extracted)


def auditum_extract_overlays(
    source: Path | str | bytes,
    *,
    verify_signatures: bool = False,
    registry: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Verify an Auditum Record and return its akousma overlays, rehydrating any present disclosures."""
    _report, container, _archive_sha = _open_container_any(
        source,
        verify_signatures=verify_signatures,
        registry=registry,
    )
    layers, disclosures = _extract_layers_and_disclosures(container)
    return _extract_overlays_from_layers(layers, disclosures)


def auditum_to_akousma(
    source: Path | str | bytes,
    *,
    verify_signatures: bool = False,
    verify_legacy_digest: bool = False,
    apply_overlays: bool = False,
    registry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify an Auditum Record and reconstruct its canonical akousma dict losslessly.

    Raises ValueError if verification fails or if the archive does not carry
    ``ext["org.sonicfieldlabs.akousma/1"]``.
    """
    _report, container, _archive_sha = _open_container_any(
        source,
        verify_signatures=verify_signatures,
        registry=registry,
    )
    layers, disclosures = _extract_layers_and_disclosures(container)
    genesis_id = container.manifest["genesis_id"]

    profile: dict[str, Any] | None = None
    genesis_layer = layers.get(genesis_id)
    if isinstance(genesis_layer, dict):
        ext = genesis_layer.get("ext")
        if isinstance(ext, dict) and AUDITUM_AKOUSMA_PROFILE_ID in ext:
            profile = ext[AUDITUM_AKOUSMA_PROFILE_ID]
    if profile is None:
        for layer in layers.values():
            ext = layer.get("ext")
            if isinstance(ext, dict) and AUDITUM_AKOUSMA_PROFILE_ID in ext and "akousma_id" in ext[AUDITUM_AKOUSMA_PROFILE_ID]:
                profile = ext[AUDITUM_AKOUSMA_PROFILE_ID]
                break

    if profile is None:
        raise ValueError(
            "Auditum archive does not carry the org.sonicfieldlabs.akousma/1 profile; "
            "use auditum_summary_for_index() for external Tier 0 records"
        )

    errors = validate_auditum_akousma_profile(profile)
    if errors:
        raise ValueError("Invalid org.sonicfieldlabs.akousma/1 profile: " + "; ".join(errors))

    record: dict[str, Any] = {
        "akousma_id": profile["akousma_id"],
        "schema_version": profile["schema_version"],
        "created_at": profile.get("created_at") or (genesis_layer or {}).get("created_at", "1970-01-01T00:00:00Z"),
        "provenance": deepcopy(profile["provenance"]),
        "lineage": deepcopy(profile["lineage"]),
    }
    if "session_id" in profile:
        record["session_id"] = profile["session_id"]
    if "record_kind" in profile:
        record["record_kind"] = profile["record_kind"]
    if "subject" in profile:
        record["subject"] = profile["subject"]
    if "summary" in profile:
        record["summary"] = profile["summary"]
    if "capture" in profile:
        record["capture"] = deepcopy(profile["capture"])
    if "covenant" in profile:
        cov = deepcopy(profile["covenant"])
        cov.pop("content_included", None)
        record["covenant"] = cov
    if "listening" in profile:
        record["listening"] = deepcopy(profile["listening"])
    if "auditum" in profile:
        record["auditum"] = deepcopy(profile["auditum"])
    if "tags" in profile:
        record["tags"] = list(profile["tags"])
    if "annotations" in profile:
        record["annotations"] = deepcopy(profile["annotations"])
    if "extensions" in profile:
        record["extensions"] = deepcopy(profile["extensions"])
    if isinstance(profile.get("extra_top_level"), dict):
        for k, v in profile["extra_top_level"].items():
            record[k] = deepcopy(v)

    # Restore export-safe audio_meta
    audio_meta = profile.get("audio_meta")
    if isinstance(audio_meta, dict):
        audio_out: dict[str, Any] = {"asset_id": audio_meta["asset_id"]}
        for key in ("type", "content_hash", "duration_seconds", "sample_rate", "channels", "provenance_id"):
            if key in audio_meta:
                audio_out[key] = deepcopy(audio_meta[key])
        record["audio"] = audio_out

    # Re-hydrate offloaded heavy DSP feature arrays losslessly
    if isinstance(profile.get("offloaded_features"), list):
        _restore_offloaded_features(record, profile["offloaded_features"], container.payloads)

    # Reattach Merkle-isolated disclosures when present (silently omitted when redacted)
    for binding in profile.get("disclosure_bindings") or []:
        did = binding.get("disclosure_id")
        disc = disclosures.get(did)
        if disc is None:
            continue
        payload = disc.get("payload") or {}
        target = binding.get("target_field")
        if target == "location" and isinstance(payload.get("location"), dict):
            record["location"] = deepcopy(payload["location"])
        elif target == "private_entries" and isinstance(payload.get("private_entries"), list):
            _restore_private_entries(record, payload["private_entries"])
        elif target == "audio.uri" and isinstance(payload.get("audio_uri"), str) and isinstance(record.get("audio"), dict):
            record["audio"]["uri"] = payload["audio_uri"]

    # Clean empty container keys that did not exist in strict 1.9 representation records
    if record.get("schema_version") == "1.9.0":
        for opt_empty in ("listening", "tags", "annotations"):
            if opt_empty in record and not record[opt_empty]:
                record.pop(opt_empty, None)

    if verify_legacy_digest and "legacy_source_sha256" in profile:
        recomputed = canonical_legacy_sha256(record)
        if recomputed != profile["legacy_source_sha256"]:
            # RFC 8785 JCS normalizes IEEE-754 integer-valued floats (e.g. 8.0 -> 8);
            # accept when genesis legacy_digests confirms exact RFC 8785 JCS equivalence.
            jcs_digests = {
                item.get("digest")
                for item in ((genesis_layer or {}).get("legacy_digests") or [])
                if isinstance(item, dict) and item.get("canonicalization") == "rfc8785-jcs"
            }
            if sha256_jcs_hex(record) not in jcs_digests:
                raise ValueError(
                    f"Legacy digest mismatch after reconstruction: {recomputed} != {profile['legacy_source_sha256']}"
                )

    if apply_overlays:
        from . import _fold_overlays

        overlays = _extract_overlays_from_layers(layers, disclosures)
        if overlays:
            record = _fold_overlays(record, overlays)

    return record


def auditum_summary_for_index(
    source: Path | str | bytes,
    *,
    verify_signatures: bool = False,
    registry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify and summarize any Auditum Record (Tier 0 external OR SFL-profiled) for store indexing."""
    report, container, archive_sha256 = _open_container_any(
        source,
        verify_signatures=verify_signatures,
        registry=registry,
    )
    manifest = container.manifest
    layers, disclosures = _extract_layers_and_disclosures(container)
    genesis_id = manifest["genesis_id"]
    genesis_layer = layers.get(genesis_id)

    akousma_id: str | None = None
    is_sfl_akousma = AUDITUM_AKOUSMA_PROFILE_ID in manifest.get("profiles", [])
    if isinstance(genesis_layer, dict):
        sfl_ext = (genesis_layer.get("ext") or {}).get(AUDITUM_AKOUSMA_PROFILE_ID)
        if isinstance(sfl_ext, dict) and isinstance(sfl_ext.get("akousma_id"), str):
            akousma_id = sfl_ext["akousma_id"]
            is_sfl_akousma = True
    if akousma_id is None:
        for lid in manifest.get("logical_ids") or []:
            if isinstance(lid, str) and lid.startswith(_AKOUSMA_URN_PREFIX):
                akousma_id = lid.removeprefix(_AKOUSMA_URN_PREFIX)
                break

    listener_kinds_set: set[str] = set()
    has_disputes = False
    has_absences = any(
        isinstance(m, dict) and (m.get("status") in ("absent", "withheld", "ephemeral_local") or "absence_kind" in m)
        for m in (manifest.get("media") or [])
    )
    forgetting_tombstones: list[dict[str, Any]] = []
    earliest_created_at: str | None = None

    for lid, layer in sorted(layers.items()):
        ts = layer.get("created_at")
        if isinstance(ts, str) and (earliest_created_at is None or ts < earliest_created_at):
            earliest_created_at = ts
        kind = layer.get("kind")
        if kind == "encounter" and isinstance(layer.get("media_absence"), dict):
            has_absences = True
        elif kind == "observation":
            listener = layer.get("listener")
            if isinstance(listener, dict) and isinstance(listener.get("type"), str):
                listener_kinds_set.add(listener["type"])
        elif kind == "dispute":
            has_disputes = True
        elif kind == "governance":
            if layer.get("subtype") == "refusal" or layer.get("withheld") or layer.get("absences"):
                has_absences = True
        elif kind == "forgetting":
            has_absences = True
            forgetting_tombstones.append({
                "layer_id": lid,
                "pruned_layer_ids": list(layer.get("pruned_layer_ids") or []),
                "pruned_media_sha256": list(layer.get("pruned_media_sha256") or []),
                "pruned_disclosure_ids": list(layer.get("pruned_disclosure_ids") or []),
                "authority": str(layer.get("authority") or ""),
                "reason": str(layer.get("reason") or ""),
            })

    subject = (
        str(genesis_layer.get("subject"))
        if isinstance(genesis_layer, dict) and isinstance(genesis_layer.get("subject"), str)
        else f"Auditum Record ({genesis_id[:19]}...)"
    )
    created_at = (
        str(genesis_layer.get("created_at"))
        if isinstance(genesis_layer, dict) and isinstance(genesis_layer.get("created_at"), str)
        else (earliest_created_at or "1970-01-01T00:00:00Z")
    )

    return {
        "genesis_id": genesis_id,
        "head_ids": list(manifest.get("head_ids") or []),
        "profiles": list(manifest.get("profiles") or []),
        "required_profiles": list(manifest.get("required_profiles") or []),
        "projection": str(manifest.get("projection") or "absent"),
        "created_at": created_at,
        "subject": subject,
        "logical_ids": list(manifest.get("logical_ids") or []),
        "akousma_id": akousma_id,
        "media": deepcopy(manifest.get("media") or []),
        "listener_kinds": sorted(listener_kinds_set),
        "layer_count": report.layer_count,
        "has_disputes": has_disputes,
        "has_absences": has_absences,
        "forgetting_tombstones": forgetting_tombstones,
        "pruning": report.pruning,
        "is_sfl_akousma": is_sfl_akousma,
        "signatures_count": report.signature_count,
        "signatures_verified": report.signatures_verified,
        "disclosures_count": len(disclosures),
        "archive_sha256": archive_sha256,
    }


__all__ = [
    "AUDITUM_AKOUSMA_PROFILE_ID",
    "AUDITUM_CORE_PROFILE_ID",
    "AUDITUM_GOVERNANCE_PROFILE_ID",
    "LEGACY_CANONICALIZATION",
    "FEATURE_OFFLOAD_THRESHOLD_BYTES",
    "canonical_legacy_sha256",
    "load_auditum_akousma_profile_schema",
    "validate_auditum_akousma_profile",
    "akousma_to_auditum",
    "auditum_extract_overlays",
    "auditum_to_akousma",
    "auditum_summary_for_index",
]
