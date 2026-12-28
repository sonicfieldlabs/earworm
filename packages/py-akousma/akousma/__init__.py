"""akousma — Python reference implementation of the Sonic Field akousma protocol.

An *akousma* is one sound's memory record (audio + provenance + listening + lineage);
the *akousmata* is the shared cross-app store. This package is consumed by oída, germ,
and algophony so they read/write one shared memory layer with one lineage model.

See earworm/docs/akousma_spec_v1.md and earworm/docs/akousmata-store.md.
"""
from __future__ import annotations

import heapq
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import time
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = "1.6.0"
AUDITUM_CONTRACT = "earworm/auditum/v2"
LEGACY_AUDITUM_CONTRACT = "earworm/auditum/v1"
FORGETTING_RECEIPT_CONTRACT = "earworm/forgetting-receipt/v1"
OVERLAY_CONTRACT = "earworm/record-overlay/v1"
OVERLAY_KINDS = (
    "summary_rename",
    "evaluation",
    "relation",
    "annotation",
    "lineage_attestation",
    "relisten",
)
_SCHEMA_PATH = Path(__file__).with_name("akousma.schema.json")

RELATION_TYPES = (
    "variant_of",
    "response_to",
    "same_source_as",
    "recurrence_of",
    "series_with",
    "compares_with",
    "replaces",
    "other",
)

PIPELINE_EFFECTS = (
    "capture",
    "telephony",
    "acousmatization",
    "amplification",
    "phonofixation",
    "phonogeneration",
    "reshaping",
)

LOCATION_SOURCES = ("gps", "network", "manual", "config", "inferred")

CAPTURE_DIRECTIONS = ("past", "future", "live")

AUDITUM_LISTENER_TYPES = (
    "human", "agent", "hybrid", "community", "institution", "sensor",
    "habitat", "other_animal", "ensemble", "other",
)
AUDITUM_ABSENCE_KINDS = (
    "unavailable",
    "withheld",
    "refused",
    "not_retained",
    "forgotten",
)
AUDITUM_DISAGREEMENT_STATUSES = ("preserved", "resolved", "undetermined")
AUDITUM_ACTION_STATUSES = ("proposed", "authorized", "refused", "executed", "failed", "reverted")
AUDITUM_DECISION_GATES = ("input", "capture", "inference", "memory", "output", "disclosure", "retention", "action")
AUDITUM_DECISION_OUTCOMES = ("proceed", "pause", "defer", "abstain", "refuse", "withhold", "forget", "do_not_act")

RECORD_CLASSES = (
    "human",
    "agent",
    "hybrid",
    "plural_other",
    "decision_only",
    "legacy",
)

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _b32(n: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_CROCKFORD[n & 0x1F])
        n >>= 5
    return "".join(reversed(out))


def new_id(prefix: str = "akm") -> str:
    """ULID-style sortable id: 48-bit ms timestamp + 80-bit randomness, Crockford base32."""
    ms = int(time.time() * 1000)
    rand = secrets.randbits(80)
    return f"{prefix}_{_b32(ms, 10)}{_b32(rand, 16)}"


# ---------------------------------------------------------------------------
# schema / validation
# ---------------------------------------------------------------------------

def load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text())


def _has_precapture_stop(auditum_block: dict[str, Any]) -> bool:
    decisions = auditum_block.get("route_decisions")
    return isinstance(decisions, list) and any(
        isinstance(item, dict)
        and item.get("gate") in {"input", "capture"}
        and item.get("outcome") in {"pause", "defer", "abstain", "refuse", "withhold"}
        for item in decisions
    )


def _has_raw_audio_absence(auditum_block: dict[str, Any]) -> bool:
    absences = auditum_block.get("honest_absences")
    return isinstance(absences, list) and any(
        isinstance(item, dict)
        and item.get("kind") in {"unavailable", "not_retained"}
        and item.get("subject") == "raw audio"
        for item in absences
    )


def listener_types(record: dict[str, Any]) -> tuple[str, ...]:
    """Return the canonical attributable listener types in stable vocabulary order.

    This is a lossless facet: community, institution, sensor, habitat,
    other-animal, ensemble, and other listening are never relabelled as human
    or machine.
    """
    auditum_block = record.get("auditum")
    listenings = auditum_block.get("listenings") if isinstance(auditum_block, dict) else None
    if not isinstance(listenings, list):
        return ()
    present = {
        item.get("listener_type")
        for item in listenings
        if isinstance(item, dict) and item.get("listener_type") in AUDITUM_LISTENER_TYPES
    }
    return tuple(listener_type for listener_type in AUDITUM_LISTENER_TYPES if listener_type in present)


def record_class(record: dict[str, Any]) -> str:
    """Derive a coarse navigation class without replacing listener types.

    ``plural_other`` means that at least one attributable listener is outside
    the human/agent/hybrid triad; callers must inspect :func:`listener_types`
    for the preserved canonical types. Records without a usable attributable
    auditum remain ``legacy``.
    """
    auditum_block = record.get("auditum")
    if not isinstance(auditum_block, dict):
        return "legacy"
    listenings = auditum_block.get("listenings")
    if not isinstance(listenings, list):
        return "legacy"
    if not listenings:
        return "decision_only" if _has_precapture_stop(auditum_block) else "legacy"
    if any(
        not isinstance(item, dict) or item.get("listener_type") not in AUDITUM_LISTENER_TYPES
        for item in listenings
    ):
        return "legacy"
    types = set(listener_types(record))
    if types == {"human"}:
        return "human"
    if types == {"agent"}:
        return "agent"
    if types and types.issubset({"human", "agent", "hybrid"}):
        return "hybrid"
    return "plural_other"


def revision_of(record: dict[str, Any]) -> str | None:
    """Return the directly revised akousma id, if this is a revision record."""
    auditum_block = record.get("auditum")
    revision = auditum_block.get("revision") if isinstance(auditum_block, dict) else None
    target = revision.get("revises_akousma_id") if isinstance(revision, dict) else None
    return target if isinstance(target, str) and target else None


def _fallback_validation_errors(record: dict[str, Any]) -> list[str]:
    """Validate the record's required structural boundary without jsonschema."""
    errors: list[str] = []
    for key in ("akousma_id", "schema_version", "created_at", "provenance", "lineage"):
        if key not in record:
            errors.append(f"<root>: '{key}' is required")

    audio = record.get("audio")
    if audio is not None:
        if not isinstance(audio, dict):
            errors.append("audio: must be an object")
        elif "asset_id" not in audio:
            errors.append("audio: 'asset_id' is required")
    else:
        auditum_block = record.get("auditum")
        listenings = auditum_block.get("listenings") if isinstance(auditum_block, dict) else None
        common_valid = (
            isinstance(record.get("subject"), str)
            and bool(record["subject"].strip())
            and isinstance(auditum_block, dict)
            and auditum_block.get("contract") == AUDITUM_CONTRACT
            and isinstance(listenings, list)
        )
        decision_only = common_valid and not listenings and _has_precapture_stop(auditum_block)
        listening_only = common_valid and bool(listenings) and _has_raw_audio_absence(auditum_block)
        if not decision_only and not listening_only:
            errors.append(
                "<root>: audio, a decision-only subject/auditum, or a listening-only "
                "subject/auditum with an unavailable/not_retained raw-audio absence is required"
            )

    if isinstance(record.get("lineage"), dict) and "parent_akousma_ids" not in record["lineage"]:
        errors.append("lineage: 'parent_akousma_ids' is required")
    if "covenant" in record:
        errors.append("covenant: validation requires jsonschema")
    return errors


@lru_cache(maxsize=1)
def _cached_schema_validator():
    from jsonschema import Draft7Validator

    return Draft7Validator(load_schema())


@lru_cache(maxsize=1)
def _covenant_validator():
    validator = _cached_schema_validator()
    return validator.evolve(schema=validator.schema["properties"]["covenant"])


def _check_covenant(block: dict[str, Any]) -> None:
    problem = next(_covenant_validator().iter_errors(block), None)
    if problem is not None:
        path = "/".join(str(part) for part in problem.path)
        raise ValueError(f"covenant: invalid {path or 'block'} ({problem.validator})")


def validation_errors(record: dict[str, Any], *, validate_native=None, resolve_object=None) -> list[str]:
    """Return human-readable validation errors ([] if valid). Uses jsonschema if
    available, else a minimal built-in check of required blocks."""
    if not isinstance(record, dict) or record.get("schema_version") not in {"1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0", "1.6.0", "1.7.0", "1.8.0", "1.9.0"}:
        return ["Unsupported record schema version"]
    if record.get("schema_version") == "1.9.0":
        from .representations import record_19_errors
        return record_19_errors(record, validate_native=validate_native, resolve_object=resolve_object)
    if record.get("schema_version") == "1.8.0":
        from .spectral import record_18_errors
        return record_18_errors(record, validate_native=validate_native, resolve_object=resolve_object)
    if isinstance(record, dict) and record.get("schema_version") == "1.7.0":
        from .record_evolution import next_record_errors

        return next_record_errors(record)
    try:
        validator = _cached_schema_validator()
        return [
            f"{'/'.join(str(p) for p in e.path) or '<root>'}: {e.message}"
            for e in sorted(validator.iter_errors(record), key=lambda e: list(e.path))
        ]
    except ModuleNotFoundError:
        return _fallback_validation_errors(record)


def is_valid(record: dict[str, Any]) -> bool:
    return not validation_errors(record)


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_akousma(
    *,
    audio: dict[str, Any] | None = None,
    originating_app: str,
    source_type: str = "recorded",
    origin: str = "file",
    listening: dict[str, Any] | None = None,
    parent_akousma_ids: Iterable[str] | None = None,
    operation: str | None = None,
    prompt: str | None = None,
    model: str | None = None,
    params: dict[str, Any] | None = None,
    relations: Iterable[dict[str, Any]] | None = None,
    tags: Iterable[str] | None = None,
    extensions: dict[str, Any] | None = None,
    session_id: str | None = None,
    summary: str | None = None,
    location: dict[str, Any] | None = None,
    capture: dict[str, Any] | None = None,
    covenant: dict[str, Any] | None = None,
    auditum: dict[str, Any] | None = None,
    subject: str | None = None,
) -> dict[str, Any]:
    """Build an akousma v1.6 record.

    Normal records require ``audio.asset_id``. A decision-only record may omit
    audio only when ``subject`` is category-level text and an auditum/v2
    capture/input decision records why the ear never opened. A listening-only
    record may omit audio when it has an attributable auditum/v2 listening and
    an honest absence saying raw audio was unavailable or not retained.
    """
    if audio is not None and (not isinstance(audio.get("asset_id"), str) or not audio["asset_id"]):
        raise ValueError("new_akousma: audio.asset_id is required when audio is supplied")
    if audio is None:
        listenings = auditum.get("listenings") if isinstance(auditum, dict) else None
        common_valid = (
            isinstance(subject, str)
            and bool(subject.strip())
            and isinstance(auditum, dict)
            and auditum.get("contract") == AUDITUM_CONTRACT
            and isinstance(listenings, list)
        )
        decision_only = common_valid and not listenings and _has_precapture_stop(auditum)
        listening_only = common_valid and bool(listenings) and _has_raw_audio_absence(auditum)
        if not decision_only and not listening_only:
            raise ValueError(
                "new_akousma: audio may be omitted only for a decision-only auditum/v2 "
                "input/capture stop, or for a listening-only auditum/v2 record with an "
                "unavailable/not_retained raw-audio absence"
            )
    lineage: dict[str, Any] = {"parent_akousma_ids": list(parent_akousma_ids or [])}
    for k, v in (("operation", operation), ("prompt", prompt), ("model", model)):
        if v is not None:
            lineage[k] = v
    if params:
        lineage["params"] = params
    if relations:
        lineage["relations"] = [dict(rel) for rel in relations]
    record: dict[str, Any] = {
        "akousma_id": new_id(),
        "schema_version": SCHEMA_VERSION,
        "created_at": _utc_now(),
        "provenance": {
            "source_type": source_type,
            "origin": origin,
            "originating_app": originating_app,
            "created_at": _utc_now(),
        },
        "listening": listening or {},
        "lineage": lineage,
        "tags": list(tags or []),
        "annotations": {},
        "extensions": extensions or {},
    }
    if audio is not None:
        record["audio"] = audio
    if subject:
        record["subject"] = subject
    if session_id:
        record["session_id"] = session_id
    if summary:
        record["summary"] = summary
    if location:
        record["location"] = dict(location)
    if capture:
        record["capture"] = dict(capture)
    if covenant is not None:
        _check_covenant(covenant)
        record["covenant"] = dict(covenant)
    if auditum:
        record["auditum"] = dict(auditum)
    return record


def relation(rel_type: str, target_akousma_id: str, note: str | None = None) -> dict[str, Any]:
    """Build a typed lineage relation (kinship link, not causal parenthood)."""
    if rel_type not in RELATION_TYPES:
        raise ValueError(f"unknown relation type: {rel_type}. Valid types: {', '.join(RELATION_TYPES)}")
    rel: dict[str, Any] = {"type": rel_type, "target_akousma_id": target_akousma_id}
    if note:
        rel["note"] = note
    return rel


def add_listening(
    record: dict[str, Any],
    namespace: str,
    payload: dict[str, Any],
    *,
    contract: str | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    """Attach a producer's listening entry under its namespace using the v1.1
    envelope: ``{contract?, created_at, summary?, payload}``. Additive: never
    reshapes another producer's block."""
    entry: dict[str, Any] = {"created_at": _utc_now(), "payload": payload}
    if contract:
        entry["contract"] = contract
    if summary:
        entry["summary"] = summary
    record.setdefault("listening", {})[namespace] = entry
    return record


def location(
    lat: float,
    lon: float,
    *,
    accuracy_m: float | None = None,
    altitude_m: float | None = None,
    label: str | None = None,
    source: str | None = None,
    captured_at: str | None = None,
) -> dict[str, Any]:
    """Build a v1.2 location block: where the sound was heard. Optional and
    consent-scoped — attach only when the listener granted it."""
    if isinstance(lat, bool) or isinstance(lon, bool):
        raise ValueError("location: lat and lon must be finite numbers")
    lat = float(lat)
    lon = float(lon)
    if not math.isfinite(lat) or not -90.0 <= lat <= 90.0:
        raise ValueError(f"location: lat must be within [-90, 90], got {lat}")
    if not math.isfinite(lon) or not -180.0 <= lon <= 180.0:
        raise ValueError(f"location: lon must be within [-180, 180], got {lon}")
    if source is not None and source not in LOCATION_SOURCES:
        raise ValueError(f"location: unknown source {source!r}. Valid sources: {', '.join(LOCATION_SOURCES)}")
    loc: dict[str, Any] = {"lat": lat, "lon": lon}
    if accuracy_m is not None:
        if isinstance(accuracy_m, bool):
            raise ValueError("location: accuracy_m must be a finite number >= 0")
        accuracy_val = float(accuracy_m)
        if not math.isfinite(accuracy_val) or accuracy_val < 0:
            raise ValueError(f"location: accuracy_m must be finite and >= 0, got {accuracy_m}")
        loc["accuracy_m"] = accuracy_val
    if altitude_m is not None:
        if isinstance(altitude_m, bool):
            raise ValueError("location: altitude_m must be a finite number")
        altitude_val = float(altitude_m)
        if not math.isfinite(altitude_val):
            raise ValueError(f"location: altitude_m must be finite, got {altitude_m}")
        loc["altitude_m"] = altitude_val
    if label:
        loc["label"] = label
    if source:
        loc["source"] = source
    loc["captured_at"] = captured_at or _utc_now()
    return loc


def capture(
    direction: str | None = None,
    *,
    seconds: float | None = None,
    trigger: str | None = None,
    armed_at: str | None = None,
    triggered_at: str | None = None,
) -> dict[str, Any]:
    """Build a v1.2 capture block: how the listening was triggered. ``past``
    slices the ring buffer that was already recording when the trigger fired;
    ``future`` records the window after it; ``live`` is an open-ended session."""
    if direction is not None and direction not in CAPTURE_DIRECTIONS:
        raise ValueError(
            f"capture: unknown direction {direction!r}. Valid directions: {', '.join(CAPTURE_DIRECTIONS)}"
        )
    cap: dict[str, Any] = {}
    if direction:
        cap["direction"] = direction
    if seconds is not None:
        if isinstance(seconds, bool):
            raise ValueError("capture: seconds must be a finite number >= 0")
        seconds_val = float(seconds)
        if not math.isfinite(seconds_val) or seconds_val < 0:
            raise ValueError(f"capture: seconds must be finite and >= 0, got {seconds}")
        cap["seconds"] = seconds_val
    if trigger:
        cap["trigger"] = trigger
    if armed_at:
        cap["armed_at"] = armed_at
    cap["triggered_at"] = triggered_at or _utc_now()
    return cap


def covenant(
    covenant_id: str,
    *,
    name: str | None = None,
    version: str | None = None,
    contract: str | None = None,
    sha256_hex: str | None = None,
    extends: Iterable[str] | None = None,
    rules_applied: Iterable[str] | None = None,
    withheld: Iterable[dict[str, Any]] | None = None,
    commitments: int | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Build a v1.3 covenant block: under which ethics this was listened.

    Carries the listening covenant's identity (id, hash, lineage) and its
    honest absence — what was withheld under its rules, counted and attributed,
    never described. The covenant's full text stays with its author; the
    record stays export-safe by construction."""
    if not isinstance(covenant_id, str) or not covenant_id.strip():
        raise ValueError("covenant: id must be a non-empty string")
    block: dict[str, Any] = {"id": covenant_id.strip()}
    if name:
        block["name"] = name
    if version:
        block["version"] = version
    if contract:
        block["contract"] = contract
    if sha256_hex:
        block["sha256"] = sha256_hex
    for key, items in (("extends", extends), ("rules_applied", rules_applied), ("withheld", withheld)):
        if items is not None:
            if isinstance(items, (str, bytes, dict)) or not isinstance(items, Iterable):
                raise ValueError(f"covenant: {key} must be an array")
            if values := list(items):
                block[key] = values
    if commitments is not None:
        block["commitments"] = commitments
    if note:
        block["note"] = note
    _check_covenant(block)
    if "withheld" in block:
        block["withheld"] = [dict(item) for item in block["withheld"]]
    return block


def route_decision(
    decision_id: str,
    *,
    gate: str,
    outcome: str,
    subject: str,
    reason: str,
    actor: str,
    decided_at: str | None = None,
    authority_mode: str = "observe_only",
    listening_id: str | None = None,
    producer_contract: str | None = None,
    producer_decision_ref: str | None = None,
    covenant_ref: str | None = None,
    granted_by: str | None = None,
    requires_confirmation: bool = True,
    reversible: bool = True,
    note: str | None = None,
) -> dict[str, Any]:
    """Build one addressable auditum/v2 gate decision."""
    if gate not in AUDITUM_DECISION_GATES:
        raise ValueError(f"route_decision: gate must be one of {', '.join(AUDITUM_DECISION_GATES)}")
    if outcome not in AUDITUM_DECISION_OUTCOMES:
        raise ValueError(f"route_decision: outcome must be one of {', '.join(AUDITUM_DECISION_OUTCOMES)}")
    decision: dict[str, Any] = {
        "decision_id": decision_id,
        "gate": gate,
        "outcome": outcome,
        "subject": subject,
        "reason": reason,
        "decided_at": decided_at or _utc_now(),
        "authority": {
            "mode": authority_mode,
            "actor": actor,
            "requires_confirmation": bool(requires_confirmation),
            "reversible": bool(reversible),
        },
    }
    for key, value in (
        ("listening_id", listening_id),
        ("producer_contract", producer_contract),
        ("producer_decision_ref", producer_decision_ref),
        ("note", note),
    ):
        if value is not None:
            decision[key] = value
    for key, value in (("covenant_ref", covenant_ref), ("granted_by", granted_by)):
        if value is not None:
            decision["authority"][key] = value
    return decision


def auditum(
    *,
    listenings: Iterable[dict[str, Any]] | None = None,
    disagreements: Iterable[dict[str, Any]] | None = None,
    honest_absences: Iterable[dict[str, Any]] | None = None,
    actions: Iterable[dict[str, Any]] | None = None,
    route_decisions: Iterable[dict[str, Any]] | None = None,
    ensemble: dict[str, Any] | None = None,
    revision: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the v1.6 addressable auditum/v2 block.

    Each listening remains attributable to one listener and report namespace;
    disagreement is preserved between listening ids rather than collapsed into
    consensus. Action proposals carry authority separately from capability.
    "Tokenized" in the protocol means structured and referenceable, never a
    financial token.
    """
    listening_items = [dict(item) for item in listenings or []]

    required_listening = (
        "listening_id",
        "listener_id",
        "listener_type",
        "created_at",
        "report_namespace",
        "contract",
    )
    listening_ids: set[str] = set()
    for index, item in enumerate(listening_items):
        for key in required_listening:
            if not isinstance(item.get(key), str) or not item[key]:
                raise ValueError(f"auditum: listenings[{index}].{key} must be a non-empty string")
        if item["listener_type"] not in AUDITUM_LISTENER_TYPES:
            raise ValueError(
                f"auditum: listenings[{index}].listener_type must be one of "
                f"{', '.join(AUDITUM_LISTENER_TYPES)}"
            )
        if item["listening_id"] in listening_ids:
            raise ValueError(f"auditum: duplicate listening_id {item['listening_id']!r}")
        listening_ids.add(item["listening_id"])

    disagreement_items = [dict(item) for item in disagreements or []]
    for index, item in enumerate(disagreement_items):
        ids = item.get("listening_ids")
        if not isinstance(ids, list) or len(set(ids)) < 2:
            raise ValueError(f"auditum: disagreements[{index}] needs at least two listening_ids")
        if not set(ids).issubset(listening_ids):
            raise ValueError(f"auditum: disagreements[{index}] references an unknown listening_id")
        if item.get("status") not in AUDITUM_DISAGREEMENT_STATUSES:
            raise ValueError(
                f"auditum: disagreements[{index}].status must be one of "
                f"{', '.join(AUDITUM_DISAGREEMENT_STATUSES)}"
            )
        if item.get("status") == "resolved" and (
            not isinstance(item.get("resolution_note"), str)
            or not item["resolution_note"].strip()
        ):
            raise ValueError(
                f"auditum: disagreements[{index}].resolution_note must be a non-empty string when resolved"
            )
        positions = item.get("positions")
        if not isinstance(positions, list) or len(positions) < 2:
            raise ValueError(f"auditum: disagreements[{index}] needs at least two positions")
        if any(position.get("listening_id") not in ids for position in positions if isinstance(position, dict)):
            raise ValueError(f"auditum: disagreements[{index}] position is not attributable to its listenings")

    absence_items = [dict(item) for item in honest_absences or []]
    for index, item in enumerate(absence_items):
        if item.get("kind") not in AUDITUM_ABSENCE_KINDS:
            raise ValueError(
                f"auditum: honest_absences[{index}].kind must be one of "
                f"{', '.join(AUDITUM_ABSENCE_KINDS)}"
            )

    action_items = [dict(item) for item in actions or []]
    for index, item in enumerate(action_items):
        if item.get("status") not in AUDITUM_ACTION_STATUSES:
            raise ValueError(
                f"auditum: actions[{index}].status must be one of "
                f"{', '.join(AUDITUM_ACTION_STATUSES)}"
            )

    decision_items = [dict(item) for item in route_decisions or []]
    if not decision_items:
        raise ValueError("auditum: auditum/v2 requires at least one route decision")
    decision_ids: set[str] = set()
    required_decision = ("decision_id", "gate", "outcome", "subject", "reason", "decided_at", "authority")
    for index, item in enumerate(decision_items):
        for key in required_decision:
            if key not in item:
                raise ValueError(f"auditum: route_decisions[{index}].{key} is required")
        decision_id = item.get("decision_id")
        if not isinstance(decision_id, str) or not decision_id:
            raise ValueError(f"auditum: route_decisions[{index}].decision_id must be a non-empty string")
        if decision_id in decision_ids:
            raise ValueError(f"auditum: duplicate decision_id {decision_id!r}")
        decision_ids.add(decision_id)
        if item.get("gate") not in AUDITUM_DECISION_GATES:
            raise ValueError(f"auditum: route_decisions[{index}].gate must be one of {', '.join(AUDITUM_DECISION_GATES)}")
        if item.get("outcome") not in AUDITUM_DECISION_OUTCOMES:
            raise ValueError(f"auditum: route_decisions[{index}].outcome must be one of {', '.join(AUDITUM_DECISION_OUTCOMES)}")
        if item.get("listening_id") is not None and item["listening_id"] not in listening_ids:
            raise ValueError(f"auditum: route_decisions[{index}] references an unknown listening_id")
        authority = item.get("authority")
        if not isinstance(authority, dict) or not isinstance(authority.get("actor"), str) or not authority["actor"]:
            raise ValueError(f"auditum: route_decisions[{index}].authority.actor must be a non-empty string")

    if not listening_items and not any(
        item.get("gate") in {"input", "capture"}
        and item.get("outcome") in {"pause", "defer", "abstain", "refuse", "withhold"}
        for item in decision_items
    ):
        raise ValueError("auditum: an empty listening list requires an input or capture stop decision")

    block: dict[str, Any] = {
        "contract": AUDITUM_CONTRACT,
        "listenings": listening_items,
        "disagreements": disagreement_items,
        "honest_absences": absence_items,
        "actions": action_items,
        "route_decisions": decision_items,
    }
    if ensemble:
        listening_refs = ensemble.get("listening_ids") if isinstance(ensemble, dict) else None
        if not isinstance(listening_refs, list) or len(set(listening_refs)) < 2 or not set(listening_refs).issubset(listening_ids):
            raise ValueError("auditum: ensemble requires at least two known listening_ids")
        if ensemble.get("kind") == "ear_swarm":
            if not ensemble.get("influence_edges") or ensemble.get("permissions_preserved") is not True or ensemble.get("disagreements_preserved") is not True:
                raise ValueError("auditum: ear_swarm requires influence plus preserved permissions and disagreements")
            for edge in ensemble["influence_edges"]:
                if not isinstance(edge, dict) or edge.get("from_listening_id") not in listening_ids or edge.get("to_listening_id") not in listening_ids:
                    raise ValueError("auditum: ear_swarm influence edges must reference known listenings")
        block["ensemble"] = dict(ensemble)
    if revision:
        block["revision"] = dict(revision)
    return block


# ---------------------------------------------------------------------------
# the shared akousmata store
# ---------------------------------------------------------------------------

def default_store_path() -> Path:
    env = os.getenv("AKOUSMATA_PATH")
    if env:
        return Path(env).expanduser()
    # Preserve an existing adjacent navigator store in source-checkout layouts.
    source_sibling = Path(__file__).resolve().parents[3].parent / "akousmata"
    if (source_sibling / "index.sqlite").exists():
        return source_sibling
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "akousmata"
    if os.name == "nt":
        base = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "akousmata"
    base = Path(os.getenv("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "akousmata"


def _topo_sort_overlays(overlays: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order overlays topologically by parent_overlay_ids, breaking ties by (created_at, overlay_id)."""
    if len(overlays) <= 1:
        return list(overlays)
    by_id: dict[str, dict[str, Any]] = {}
    for ov in overlays:
        oid = ov.get("overlay_id")
        if isinstance(oid, str) and oid:
            by_id[oid] = ov
    if len(by_id) != len(overlays):
        return sorted(
            overlays,
            key=lambda ov: (str(ov.get("created_at") or ""), str(ov.get("overlay_id") or "")),
        )
    children: dict[str, list[str]] = {oid: [] for oid in by_id}
    indegree: dict[str, int] = {oid: 0 for oid in by_id}
    for oid, ov in by_id.items():
        for pid in dict.fromkeys(ov.get("parent_overlay_ids") or []):
            if pid in by_id and pid != oid:
                children[pid].append(oid)
                indegree[oid] += 1
    ready: list[tuple[str, str]] = [
        (str(by_id[oid].get("created_at") or ""), oid)
        for oid, deg in indegree.items()
        if deg == 0
    ]
    heapq.heapify(ready)
    ordered: list[dict[str, Any]] = []
    while ready:
        _, oid = heapq.heappop(ready)
        ordered.append(by_id[oid])
        for cid in children[oid]:
            indegree[cid] -= 1
            if indegree[cid] == 0:
                heapq.heappush(ready, (str(by_id[cid].get("created_at") or ""), cid))
    if len(ordered) < len(overlays):
        seen = {ov["overlay_id"] for ov in ordered}
        ordered.extend(
            sorted(
                (ov for ov in overlays if ov["overlay_id"] not in seen),
                key=lambda ov: (str(ov.get("created_at") or ""), ov["overlay_id"]),
            )
        )
    return ordered


def _fold_overlays(base: dict[str, Any], overlays: list[dict[str, Any]]) -> dict[str, Any]:
    """Fold append-only overlays over a deep copy of base in causal topological order."""
    from copy import deepcopy

    effective = deepcopy(base)
    for overlay in _topo_sort_overlays(overlays):
        kind = overlay["kind"]
        payload = overlay.get("payload") if isinstance(overlay.get("payload"), dict) else {}
        curation = payload.get("akousmata_curation")
        if isinstance(curation, dict):
            if "tags_set" in curation and isinstance(curation["tags_set"], list):
                effective["tags"] = list(curation["tags_set"])
            if "summary_set" in curation and isinstance(curation["summary_set"], str):
                effective["summary"] = curation["summary_set"]
            elif curation.get("summary_cleared") is True:
                effective.pop("summary", None)
            if isinstance(curation.get("annotations_patch"), dict):
                effective.setdefault("annotations", {}).update(deepcopy(curation["annotations_patch"]))
            if curation.get("location_cleared") is True:
                effective.pop("location", None)
            elif isinstance(curation.get("location_set"), dict):
                effective["location"] = deepcopy(curation["location_set"])
            edited_at = curation.get("edited_at")
            if isinstance(edited_at, str) and edited_at:
                app_ext = effective.setdefault("extensions", {}).setdefault("akousmata.app", {})
                app_ext["edited_at"] = edited_at
                app_ext["curation_edited_at"] = edited_at
            rem = curation.get("relation_remove")
            if isinstance(rem, dict):
                rtype = rem.get("type")
                rtgt = rem.get("target_akousma_id")
                existing_rels = list((effective.get("lineage") or {}).get("relations") or [])
                kept = [
                    r
                    for r in existing_rels
                    if not (r.get("type") == rtype and r.get("target_akousma_id") == rtgt)
                ]
                if kept:
                    effective.setdefault("lineage", {"parent_akousma_ids": []})["relations"] = kept
                elif isinstance(effective.get("lineage"), dict):
                    effective["lineage"].pop("relations", None)
            continue

        if kind == "summary_rename":
            if "summary" in payload:
                effective["summary"] = payload["summary"]
            if isinstance(payload.get("tags"), list):
                tags = list(effective.get("tags") or [])
                for t in payload["tags"]:
                    if t not in tags:
                        tags.append(t)
                effective["tags"] = tags
        elif kind == "evaluation":
            exts = effective.setdefault("extensions", {})
            if isinstance(payload.get("namespace"), str) and "value" in payload:
                exts[payload["namespace"]] = deepcopy(payload["value"])
            elif isinstance(payload.get("namespace"), str) and "value" not in payload and len(payload) == 1:
                continue
            else:
                eval_block = dict(exts.get("algophony.eval") or {}) if isinstance(exts.get("algophony.eval"), dict) else {}
                eval_block.update(deepcopy(payload))
                exts["algophony.eval"] = eval_block
        elif kind == "relation":
            lineage = effective.setdefault("lineage", {"parent_akousma_ids": []})
            existing_rels = list(lineage.get("relations") or [])
            candidates: list[dict[str, Any]] = []
            if isinstance(payload.get("relations"), list):
                candidates.extend(r for r in payload["relations"] if isinstance(r, dict))
            elif isinstance(payload.get("relation"), dict):
                candidates.append(payload["relation"])
            elif "type" in payload and "target_akousma_id" in payload:
                candidates.append(payload)
            for rel in candidates:
                if rel not in existing_rels:
                    existing_rels.append(deepcopy(rel))
            lineage["relations"] = existing_rels
        elif kind == "annotation":
            if isinstance(payload.get("key"), str) and "value" in payload:
                effective.setdefault("annotations", {})[payload["key"]] = deepcopy(payload["value"])
            elif isinstance(payload.get("key"), str) and "value" not in payload and len(payload) == 1:
                continue
            else:
                for k, v in payload.items():
                    if k == "tags" and isinstance(v, list):
                        tags = list(effective.get("tags") or [])
                        for t in v:
                            if t not in tags:
                                tags.append(t)
                        effective["tags"] = tags
                    elif k == "location_set" and isinstance(v, dict) and "lat" in v and "lon" in v:
                        effective["location"] = deepcopy(v)
                    else:
                        effective.setdefault("annotations", {})[k] = deepcopy(v)
        elif kind == "lineage_attestation":
            exts = effective.setdefault("extensions", {})
            att_list = list(exts.get("lineage_attestations") or []) if isinstance(exts.get("lineage_attestations"), list) else []
            att_entry = deepcopy(payload)
            att_entry.setdefault("overlay_id", overlay["overlay_id"])
            att_entry.setdefault("supersedes_owner_record", False)
            att_list.append(att_entry)
            exts["lineage_attestations"] = att_list
        elif kind == "relisten":
            exts = effective.setdefault("extensions", {})
            rel_list = list(exts.get("relisten_overlays") or []) if isinstance(exts.get("relisten_overlays"), list) else []
            rel_list.append({
                "overlay_id": overlay["overlay_id"],
                "created_at": overlay["created_at"],
                "actor": overlay["actor"],
                "payload": deepcopy(payload),
            })
            exts["relisten_overlays"] = rel_list
            ns = payload.get("namespace")
            entry = payload.get("entry")
            if isinstance(ns, str) and isinstance(entry, dict):
                listening = effective.setdefault("listening", {})
                if ns not in listening:
                    listening[ns] = deepcopy(entry)
    return effective


class AkousmataStore:
    """SQLite-indexed, content-addressed shared store for akousma records."""

    _REQUIRED_TABLES = frozenset({
        "akousmata",
        "lineage_edges",
        "relation_edges",
        "listener_type_index",
        "forgetting_receipts",
        "run_memories",
        "circuit_steps",
        "record_overlays",
        "auditum_records",
    })
    _REQUIRED_COLUMNS = frozenset({
        "lat",
        "lon",
        "covenant_id",
        "auditum_contract",
        "listening_count",
        "disagreement_count",
        "honest_absence_count",
        "route_decision_count",
        "stop_decision_count",
        "record_class",
        "revision_of",
    })

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = (Path(root).expanduser() if root else default_store_path()).resolve()
        self.objects_dir = self.root / "objects"
        if self.objects_dir.is_symlink():
            raise ValueError("The object directory must not be a symlink")
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.auditum_dir = self.root / "auditum"
        if self.auditum_dir.is_symlink():
            raise ValueError("The auditum directory must not be a symlink")
        self.auditum_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "index.sqlite"
        self.conn = sqlite3.connect(self.db_path, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=30000")
        mode_row = self.conn.execute("PRAGMA journal_mode").fetchone()
        if mode_row is None or str(mode_row[0]).lower() != "wal":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self._init_db()

    def _schema_ready(self) -> bool:
        tables = {
            row[0]
            for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not self._REQUIRED_TABLES.issubset(tables):
            return False
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(akousmata)").fetchall()}
        return self._REQUIRED_COLUMNS.issubset(columns)

    def _init_db(self) -> None:
        if self._schema_ready():
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._schema_ready():
                self.conn.rollback()
                return
            listener_index_existed = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='listener_type_index'"
            ).fetchone() is not None
            circuit_index_existed = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='circuit_steps'"
            ).fetchone() is not None
            for ddl in (
                """
                CREATE TABLE IF NOT EXISTS akousmata (
                  akousma_id      TEXT PRIMARY KEY,
                  created_at      TEXT NOT NULL,
                  originating_app TEXT,
                  source_type     TEXT,
                  origin          TEXT,
                  content_hash    TEXT,
                  session_id      TEXT,
                  record_class    TEXT NOT NULL DEFAULT 'legacy',
                  revision_of     TEXT,
                  record          TEXT NOT NULL
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS lineage_edges (
                  child_id  TEXT NOT NULL,
                  parent_id TEXT NOT NULL,
                  PRIMARY KEY (child_id, parent_id)
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_lineage_parent ON lineage_edges(parent_id)",
                """
                CREATE TABLE IF NOT EXISTS relation_edges (
                  from_id  TEXT NOT NULL,
                  rel_type TEXT NOT NULL,
                  to_id    TEXT NOT NULL,
                  PRIMARY KEY (from_id, rel_type, to_id)
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_relation_to ON relation_edges(to_id)",
                """
                CREATE TABLE IF NOT EXISTS listener_type_index (
                  akousma_id   TEXT NOT NULL,
                  listener_type TEXT NOT NULL,
                  PRIMARY KEY (akousma_id, listener_type)
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_listener_type ON listener_type_index(listener_type, akousma_id)",
                "CREATE INDEX IF NOT EXISTS idx_akousmata_hash ON akousmata(content_hash)",
                "CREATE INDEX IF NOT EXISTS idx_akousmata_created ON akousmata(created_at)",
                """
                CREATE TABLE IF NOT EXISTS forgetting_receipts (
                  receipt_id             TEXT PRIMARY KEY,
                  akousma_id             TEXT NOT NULL,
                  created_at             TEXT NOT NULL,
                  actor                  TEXT NOT NULL,
                  reason                 TEXT NOT NULL,
                  receipt                TEXT NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_forgetting_akousma ON forgetting_receipts(akousma_id, created_at)",
                """
                CREATE TABLE IF NOT EXISTS run_memories (
                  session_id TEXT PRIMARY KEY,
                  revision   INTEGER NOT NULL,
                  updated_at TEXT NOT NULL,
                  memory     TEXT NOT NULL
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS circuit_steps (
                  akousma_id   TEXT NOT NULL,
                  step_id      TEXT NOT NULL,
                  session_id   TEXT NOT NULL,
                  source_key   TEXT NOT NULL,
                  at           TEXT NOT NULL,
                  move         TEXT NOT NULL,
                  layer        TEXT NOT NULL,
                  depth        INTEGER NOT NULL,
                  status       TEXT NOT NULL,
                  decider_kind TEXT NOT NULL,
                  decider      TEXT NOT NULL,
                  primary_mode TEXT,
                  confidence   TEXT,
                  PRIMARY KEY (akousma_id, step_id)
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_circuit_session ON circuit_steps(session_id, at)",
                "CREATE INDEX IF NOT EXISTS idx_circuit_source ON circuit_steps(source_key, at)",
                """
                CREATE TABLE IF NOT EXISTS record_overlays (
                  overlay_id           TEXT PRIMARY KEY,
                  target_akousma_id    TEXT NOT NULL,
                  target_record_sha256 TEXT NOT NULL,
                  parent_overlay_ids   TEXT NOT NULL,
                  kind                 TEXT NOT NULL,
                  created_at           TEXT NOT NULL,
                  actor                TEXT NOT NULL,
                  reason               TEXT,
                  payload_json         TEXT NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_overlays_target ON record_overlays(target_akousma_id, created_at, overlay_id)",
                """
                CREATE TABLE IF NOT EXISTS auditum_records (
                  genesis_id       TEXT PRIMARY KEY,
                  head_ids_json    TEXT NOT NULL,
                  profiles_json    TEXT NOT NULL,
                  projection       TEXT NOT NULL,
                  created_at       TEXT NOT NULL,
                  subject          TEXT NOT NULL,
                  logical_ids_json TEXT NOT NULL,
                  akousma_id       TEXT,
                  is_sfl_akousma   INTEGER NOT NULL DEFAULT 0,
                  pruning          TEXT NOT NULL DEFAULT 'intact',
                  has_disputes     INTEGER NOT NULL DEFAULT 0,
                  has_absences     INTEGER NOT NULL DEFAULT 0,
                  archive_sha256   TEXT NOT NULL,
                  archive_path     TEXT NOT NULL,
                  summary_json     TEXT NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_auditum_akousma ON auditum_records(akousma_id)",
                "CREATE INDEX IF NOT EXISTS idx_auditum_created ON auditum_records(created_at)",
                "CREATE INDEX IF NOT EXISTS idx_auditum_projection ON auditum_records(projection)",
            ):
                self.conn.execute(ddl)
            # v0.3: location columns, hoisted from record["location"] so the
            # listening map never scans JSON. Existing stores migrate in place.
            columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(akousmata)")}
            if "lat" not in columns:
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN lat REAL")
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN lon REAL")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_akousmata_location ON akousmata(lat, lon)")
            # v0.4: covenant identity, hoisted from record["covenant"]["id"] so
            # "everything listened under this covenant" is an indexed question.
            if "covenant_id" not in columns:
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN covenant_id TEXT")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_akousmata_covenant ON akousmata(covenant_id)")
            # v0.5 / akousma v1.4: hoist only audit indexes. Full reports stay in
            # the canonical JSON record, preserving open-record round trips.
            if "auditum_contract" not in columns:
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN auditum_contract TEXT")
            if "listening_count" not in columns:
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN listening_count INTEGER NOT NULL DEFAULT 0")
            if "disagreement_count" not in columns:
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN disagreement_count INTEGER NOT NULL DEFAULT 0")
            if "honest_absence_count" not in columns:
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN honest_absence_count INTEGER NOT NULL DEFAULT 0")
            if "route_decision_count" not in columns:
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN route_decision_count INTEGER NOT NULL DEFAULT 0")
            if "stop_decision_count" not in columns:
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN stop_decision_count INTEGER NOT NULL DEFAULT 0")
            # v0.7 / akousma v1.6: listener types stay lossless in a normalized
            # index; record_class is only a coarse navigator facet. Revision
            # targets are hoisted for chain/head lookups. Existing JSON is never
            # rewritten during migration.
            derived_index_changed = not listener_index_existed
            if "record_class" not in columns:
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN record_class TEXT NOT NULL DEFAULT 'legacy'")
                derived_index_changed = True
            if "revision_of" not in columns:
                self.conn.execute("ALTER TABLE akousmata ADD COLUMN revision_of TEXT")
                derived_index_changed = True
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_akousmata_auditum ON akousmata(auditum_contract)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_akousmata_disagreement ON akousmata(disagreement_count)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_akousmata_decision ON akousmata(route_decision_count, stop_decision_count)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_akousmata_record_class ON akousmata(record_class, created_at)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_akousmata_revision_of ON akousmata(revision_of)")
            if not circuit_index_existed:
                derived_index_changed = True
            if derived_index_changed:
                self._reindex_derived_metadata()
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    @staticmethod
    def _latlon(record: dict[str, Any]) -> tuple[float | None, float | None]:
        loc = record.get("location") or {}
        lat, lon = loc.get("lat"), loc.get("lon")
        if (
            isinstance(lat, (int, float))
            and not isinstance(lat, bool)
            and isinstance(lon, (int, float))
            and not isinstance(lon, bool)
            and math.isfinite(lat)
            and math.isfinite(lon)
        ):
            return float(lat), float(lon)
        return None, None

    @staticmethod
    def _covenant_id(record: dict[str, Any]) -> str | None:
        block = record.get("covenant") or {}
        value = block.get("id")
        return str(value) if isinstance(value, str) and value else None

    @staticmethod
    def _auditum_index(record: dict[str, Any]) -> tuple[str | None, int, int, int, int, int]:
        block = record.get("auditum")
        if not isinstance(block, dict):
            return None, 0, 0, 0, 0, 0
        contract = block.get("contract")
        listenings = block.get("listenings")
        disagreements = block.get("disagreements")
        absences = block.get("honest_absences")
        decisions = block.get("route_decisions")
        stop_outcomes = {"pause", "defer", "abstain", "refuse", "withhold", "forget", "do_not_act"}
        return (
            str(contract) if isinstance(contract, str) and contract else None,
            len(listenings) if isinstance(listenings, list) else 0,
            len(disagreements) if isinstance(disagreements, list) else 0,
            len(absences) if isinstance(absences, list) else 0,
            len(decisions) if isinstance(decisions, list) else 0,
            sum(1 for item in decisions if isinstance(item, dict) and item.get("outcome") in stop_outcomes) if isinstance(decisions, list) else 0,
        )

    def _replace_listener_type_index(self, akousma_id: str, types: Iterable[str]) -> None:
        self.conn.execute("DELETE FROM listener_type_index WHERE akousma_id=?", (akousma_id,))
        self.conn.executemany(
            "INSERT OR IGNORE INTO listener_type_index (akousma_id, listener_type) VALUES (?,?)",
            ((akousma_id, listener_type) for listener_type in types),
        )

    def _reindex_derived_metadata(self) -> None:
        """Rebuild v0.7 facets without changing canonical record JSON."""
        rows = self.conn.execute("SELECT akousma_id, record FROM akousmata").fetchall()
        self.conn.execute("DELETE FROM listener_type_index")
        for row in rows:
            try:
                record = json.loads(row["record"])
            except (TypeError, json.JSONDecodeError):
                self.conn.execute(
                    "UPDATE akousmata SET record_class='legacy', revision_of=NULL WHERE akousma_id=?",
                    (row["akousma_id"],),
                )
                continue
            if not isinstance(record, dict):
                self.conn.execute(
                    "UPDATE akousmata SET record_class='legacy', revision_of=NULL WHERE akousma_id=?",
                    (row["akousma_id"],),
                )
                continue
            self.conn.execute(
                "UPDATE akousmata SET record_class=?, revision_of=? WHERE akousma_id=?",
                (record_class(record), revision_of(record), row["akousma_id"]),
            )
            self._replace_listener_type_index(row["akousma_id"], listener_types(record))
            self._replace_circuit_index(row["akousma_id"], record)

    def _replace_circuit_index(self, akousma_id: str, record: dict[str, Any]) -> None:
        self.conn.execute("DELETE FROM circuit_steps WHERE akousma_id=?", (akousma_id,))
        extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
        circuit = extensions.get("earworm_listening_circuit")
        if not isinstance(circuit, dict) or not isinstance(circuit.get("steps"), list):
            return
        run = circuit.get("run") if isinstance(circuit.get("run"), dict) else {}
        rows = []
        for step in circuit["steps"]:
            if not isinstance(step, dict) or not step.get("step_id"):
                continue
            decider = step.get("decider") if isinstance(step.get("decider"), dict) else {}
            route = step.get("route") if isinstance(step.get("route"), dict) else {}
            outcome = step.get("outcome") if isinstance(step.get("outcome"), dict) else {}
            rows.append((
                akousma_id, str(step["step_id"]), str(run.get("session_id") or ""), str(run.get("source_key") or ""),
                str(step.get("at") or ""), str(step.get("move") or ""), str(step.get("layer") or ""),
                int(step.get("depth") or 0), str(outcome.get("status") or ""), str(decider.get("kind") or ""),
                str(decider.get("provider") or ""), route.get("primary"), route.get("confidence"),
            ))
        self.conn.executemany(
            """INSERT OR REPLACE INTO circuit_steps
               (akousma_id, step_id, session_id, source_key, at, move, layer, depth, status,
                decider_kind, decider, primary_mode, confidence)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )

    @staticmethod
    def _protected_account(record: dict[str, Any]) -> dict[str, Any]:
        """Return the listening/account fields that an in-place edit may not rewrite.

        Curators may still update tags, annotations, summary, location, consent,
        rights, ordinary extensions, and typed kinship relations. Listening-access
        declarations and retained pass adapters are protected evidence. A changed listening or
        causal account must use a fresh id and an ``auditum.revision`` link.
        """
        provenance = record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
        lineage = record.get("lineage") if isinstance(record.get("lineage"), dict) else {}
        extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
        oida = extensions.get("oida") if isinstance(extensions.get("oida"), dict) else {}
        return {
            "legacy_appeal": {"payload": oida["appeal"]} if "appeal" in oida else {},
            "listening_contract_extensions": {
                key: extensions[key] for key in ("earworm_listening_access", "akouo_pass_adapter", "earworm_listening_context", "earworm_research", "earworm_generation_decision", "earworm_observation", "earworm_matter_context", "earworm_measurements", "earworm_agent_sector", "earworm_transformation_graph", "earworm_listening_circuit", "oida.spectral", "akouo.agent-native", "oida.aperture", "oida.native-policy")
                if key in extensions
            },
            "evolution_relations": [relation for relation in lineage.get("relations", []) if relation.get("contract") == "earworm/relations/v1"],
            "record_kind": record.get("record_kind"),
            "schema_version": record.get("schema_version"),
            "created_at": record.get("created_at"),
            "audio": record.get("audio"),
            "subject": record.get("subject"),
            "listening": record.get("listening"),
            "auditum": record.get("auditum"),
            "provenance_account": {
                key: provenance.get(key)
                for key in (
                    "provenance_id",
                    "source_type",
                    "origin",
                    "originating_app",
                    "device",
                    "provider",
                    "model_id",
                    "seed",
                    "created_at",
                    "capture_conditions",
                    "pipeline_effects",
                )
            },
            "causal_lineage": {
                key: lineage.get(key)
                for key in (
                    "parent_akousma_ids",
                    "operation",
                    "prompt",
                    "model",
                    "params",
                    "event_ids",
                )
            },
        }

    # --- content-addressed audio -----------------------------------------
    def put_audio(self, data: bytes, ext: str = "wav") -> str:
        if not isinstance(ext, str) or re.fullmatch(r"[a-z0-9]{1,16}", ext) is None:
            raise ValueError("Object extension must be 1–16 lowercase ASCII letters or digits")
        digest = sha256(data).hexdigest()
        uri = f"akousmata://objects/{digest}.{ext}"
        dest = self.resolve_uri(uri, verify=True)
        if dest is None:
            raise ValueError("Object path or existing content is invalid")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.resolve_uri(uri, verify=False) != dest:
            raise ValueError("Object path changed")
        if dest.exists():
            return uri  # resolve_uri already verified the existing bytes.
        staged = None
        try:
            # Stage privately in the same filesystem. A hard link publishes all
            # completed bytes atomically, without replacing another writer's
            # object (or following a final-file symlink).
            with tempfile.NamedTemporaryFile(mode="w+b", prefix=".audio-", dir=dest.parent, delete=False) as output:
                staged = Path(output.name)
                output.write(data)
                output.flush()
                output.seek(0)
                actual = sha256()
                for chunk in iter(lambda: output.read(1024 * 1024), b""):
                    actual.update(chunk)
                if actual.hexdigest() != digest:
                    raise OSError("Staged audio content differs from its identity")
                os.fsync(output.fileno())
            if self.resolve_uri(uri, verify=False) != dest:
                raise ValueError("Object path changed")
            try:
                os.link(staged, dest)
            except FileExistsError:
                if self.resolve_uri(uri, verify=True) != dest:
                    raise ValueError("Existing object content differs from its identity")
            if os.name != "nt":
                directory_fd = os.open(dest.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
        return uri

    def resolve_uri(self, uri: str, *, content_hash: str | None = None, verify: bool = True) -> Path | None:
        """Resolve a canonical sharded object, refusing unsafe or changed bytes.

        The operator-selected store root is canonicalized when opened. Symlinks
        anywhere below it are refused, including aliases into the same store.
        A valid missing object still returns its expected path for compatibility.
        Pass ``verify=False`` on high-frequency read paths (such as HTTP byte-range
        streaming) to keep path/symlink containment checks without re-hashing the
        entire file on every slice.
        """
        if not isinstance(uri, str):
            return None
        match = re.fullmatch(r"akousmata://objects/([0-9a-f]{64})\.([a-z0-9]{1,16})", uri)
        if match is None:
            return None
        digest, ext = match.groups()
        # Existing producers use both bare SHA-256 and algorithm-prefixed
        # digests. Both bind to exactly the same locator identity.
        if content_hash is not None and content_hash not in (digest, "sha256:" + digest):
            return None
        shard = self.objects_dir / digest[:2]
        path = shard / f"{digest}.{ext}"
        try:
            if any(part.is_symlink() for part in (self.objects_dir, shard, path)):
                return None
            if self.objects_dir.resolve() != self.root / "objects" or path.resolve().parent != shard:
                return None
            if path.exists():
                if not path.is_file():
                    return None
                if verify:
                    actual = sha256()
                    with path.open("rb") as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            actual.update(chunk)
                    if actual.hexdigest() != digest:
                        return None
            return path
        except (OSError, RuntimeError, ValueError):
            return None

    # --- records ----------------------------------------------------------
    def put(self, record: dict[str, Any], *, validate_masa=None, lineage_directions=None, supported_versions=None, validate_native=None, resolve_object=None, resolve_representation=None, representation_adapter=None, supported_contracts=None, resolve_artifact=None, validate_binding=None, commit=True) -> str:
        if record.get("schema_version") == "1.9.0":
            from .representation_store import RepresentationStore
            if isinstance(representation_adapter, RepresentationStore) and representation_adapter.store is self and commit:
                return representation_adapter.put(record, supported_contracts=supported_contracts or (),
                                                  resolve_artifact=resolve_artifact, validate_binding=validate_binding)
            raise ValueError("Spec 1.9 persistence requires a representation-aware store adapter; this store has not admitted it")
        if record.get("schema_version") == "1.8.0":
            from .spectral import admit_record
            admit_record(record, supported_versions=supported_versions or (), validate_native=validate_native, resolve_object=resolve_object, resolve_representation=resolve_representation)
        errors = validation_errors(record, validate_native=validate_native, resolve_object=resolve_object)
        extensions = record.get("extensions")
        if isinstance(extensions, dict) and "earworm_listening_access" in extensions:
            from .listening_contracts import listening_access_errors

            errors.extend(listening_access_errors(extensions["earworm_listening_access"]))
        if isinstance(extensions, dict) and "earworm_listening_context" in extensions:
            from .listening_context import listening_context_errors

            errors.extend(listening_context_errors(extensions["earworm_listening_context"], record))
        if isinstance(extensions, dict) and "earworm_listening_circuit" in extensions:
            from .listening_circuit import circuit_record_errors

            errors.extend(circuit_record_errors(record))
        if errors:
            raise ValueError("invalid akousma:\n" + "\n".join(errors))
        rid = record["akousma_id"]
        revision = record.get("auditum", {}).get("revision") if isinstance(record.get("auditum"), dict) else None
        revision_target = revision_of(record)
        if isinstance(revision, dict) and revision_target == rid:
            raise ValueError("an auditum revision must use a fresh akousma_id, not revise itself")
        from .record_evolution import _same_json
        lat, lon = self._latlon(record)
        auditum_contract, listening_count, disagreement_count, honest_absence_count, route_decision_count, stop_decision_count = self._auditum_index(record)
        types = listener_types(record)
        derived_class = record_class(record)
        owns_tx = bool(commit and not self.conn.in_transaction)
        if owns_tx:
            self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self.forgotten(rid) is not None:
                raise ValueError(f"akousma {rid!r} has a forgetting receipt and cannot be silently resurrected")
            if isinstance(revision, dict):
                target = revision_target
                if not isinstance(target, str) or self.get(target) is None:
                    raise ValueError(f"auditum revision target {target!r} is not present in this store")
            if isinstance(extensions, dict) and "earworm_transformation_graph" in extensions:
                from .transformation_graph import transformation_graph_errors
                from .graph_records import graph_revision_errors
                if record.get("schema_version") not in {"1.7.0", "1.8.0"}:
                    raise ValueError("Graph persistence requires the opt-in 1.7 record contract")
                graph_errors = transformation_graph_errors(extensions["earworm_transformation_graph"],
                    validate_masa=validate_masa, lineage_directions=lineage_directions)
                if revision_target:
                    graph_errors.extend(graph_revision_errors(record, self.get(revision_target)))
                if graph_errors:
                    raise ValueError("invalid transformation graph: " + "; ".join(graph_errors))
            existing = self.get(rid)
            if existing is not None and not _same_json(self._protected_account(existing), self._protected_account(record)):
                raise ValueError(
                    f"akousma {rid!r} has an existing listening account; create a new record with auditum.revision instead of overwriting it"
                )
            self.conn.execute(
                """INSERT OR REPLACE INTO akousmata
                   (akousma_id, created_at, originating_app, source_type, origin,
                    content_hash, session_id, lat, lon, covenant_id, auditum_contract,
                    listening_count, disagreement_count, honest_absence_count,
                    route_decision_count, stop_decision_count, record_class,
                    revision_of, record)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rid,
                    record["created_at"],
                    record["provenance"].get("originating_app"),
                    record["provenance"].get("source_type"),
                    record["provenance"].get("origin"),
                    record.get("audio", {}).get("content_hash"),
                    record.get("session_id"),
                    lat,
                    lon,
                    self._covenant_id(record),
                    auditum_contract,
                    listening_count,
                    disagreement_count,
                    honest_absence_count,
                    route_decision_count,
                    stop_decision_count,
                    derived_class,
                    revision_target,
                    json.dumps(record),
                ),
            )
            self._replace_listener_type_index(rid, types)
            self._replace_circuit_index(rid, record)
            self.conn.execute("DELETE FROM lineage_edges WHERE child_id=?", (rid,))
            for parent in record.get("lineage", {}).get("parent_akousma_ids", []):
                self.conn.execute(
                    "INSERT OR IGNORE INTO lineage_edges (child_id, parent_id) VALUES (?,?)",
                    (rid, parent),
                )
            self.conn.execute("DELETE FROM relation_edges WHERE from_id=?", (rid,))
            for rel in record.get("lineage", {}).get("relations", []) or []:
                self.conn.execute(
                    "INSERT OR IGNORE INTO relation_edges (from_id, rel_type, to_id) VALUES (?,?,?)",
                    (rid, rel.get("type", "other"), rel.get("target_akousma_id", "")),
                )
            if owns_tx:
                self.conn.commit()
            elif commit:
                self.conn.commit()
        except Exception:
            if owns_tx and self.conn.in_transaction:
                self.conn.rollback()
            raise
        return rid

    def get(self, akousma_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT record FROM akousmata WHERE akousma_id=?", (akousma_id,)
        ).fetchone()
        return json.loads(row["record"]) if row else None

    def query(
        self,
        *,
        originating_app: str | None = None,
        source_type: str | None = None,
        origin: str | None = None,
        session_id: str | None = None,
        content_hash: str | None = None,
        tag: str | None = None,
        text: str | None = None,
        since: str | None = None,
        until: str | None = None,
        has_location: bool | None = None,
        covenant_id: str | None = None,
        has_auditum: bool | None = None,
        has_disagreement: bool | None = None,
        has_route_decision: bool | None = None,
        has_stop_decision: bool | None = None,
        listener_type: str | None = None,
        record_class: str | None = None,
        revision_of: str | None = None,
        exclude_record_kind: str | None = None,
        limit: int = 100,
        offset: int = 0,
        oldest_first: bool = False,
    ) -> list[dict[str, Any]]:
        clauses, args = [], []
        for col, val in (
            ("originating_app", originating_app),
            ("source_type", source_type),
            ("origin", origin),
            ("session_id", session_id),
            ("content_hash", content_hash),
            ("covenant_id", covenant_id),
            ("record_class", record_class),
            ("revision_of", revision_of),
        ):
            if val is not None:
                clauses.append(f"{col}=?")
                args.append(val)
        if since is not None:
            clauses.append("created_at>=?")
            args.append(since)
        if until is not None:
            clauses.append("created_at<=?")
            args.append(until)
        if tag is not None:
            # Exact SQL-side tag membership via JSON1 so LIMIT/OFFSET pagination is accurate
            # and LIKE wildcards (%, _) in tag names stay literal.
            clauses.append("EXISTS (SELECT 1 FROM json_each(akousmata.record, '$.tags') AS je WHERE je.value=?)")
            args.append(tag)
        if text is not None:
            clauses.append("record LIKE ?")
            args.append(f"%{text}%")
        if has_location is True:
            clauses.append("lat IS NOT NULL AND lon IS NOT NULL")
        elif has_location is False:
            clauses.append("(lat IS NULL OR lon IS NULL)")
        if has_auditum is True:
            clauses.append("auditum_contract IS NOT NULL")
        elif has_auditum is False:
            clauses.append("auditum_contract IS NULL")
        if has_disagreement is True:
            clauses.append("disagreement_count>0")
        elif has_disagreement is False:
            clauses.append("disagreement_count=0")
        if has_route_decision is True:
            clauses.append("route_decision_count>0")
        elif has_route_decision is False:
            clauses.append("route_decision_count=0")
        if has_stop_decision is True:
            clauses.append("stop_decision_count>0")
        elif has_stop_decision is False:
            clauses.append("stop_decision_count=0")
        if listener_type is not None:
            if listener_type not in AUDITUM_LISTENER_TYPES:
                raise ValueError(
                    f"query: listener_type must be one of {', '.join(AUDITUM_LISTENER_TYPES)}"
                )
            clauses.append(
                "EXISTS (SELECT 1 FROM listener_type_index AS lti "
                "WHERE lti.akousma_id=akousmata.akousma_id AND lti.listener_type=?)"
            )
            args.append(listener_type)
        if record_class is not None and record_class not in RECORD_CLASSES:
            raise ValueError(f"query: record_class must be one of {', '.join(RECORD_CLASSES)}")
        if exclude_record_kind is not None:
            clauses.append("COALESCE(json_extract(akousmata.record, '$.record_kind'), '') <> ?")
            args.append(exclude_record_kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        if offset < 0:
            raise ValueError("query: offset must be nonnegative")
        args.extend((limit, offset))
        direction = "ASC" if oldest_first else "DESC"
        # Column names and clauses above come only from fixed literals; all caller values are bound parameters.
        rows = self.conn.execute(  # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            f"SELECT record FROM akousmata {where} ORDER BY created_at {direction}, akousma_id {direction} LIMIT ? OFFSET ?", args
        ).fetchall()
        return [json.loads(r["record"]) for r in rows]

    def find_by_hash(self, content_hash: str) -> list[dict[str, Any]]:
        """All records carrying this audio content hash (dedupe / recurrence lookup)."""
        return self.query(content_hash=content_hash, limit=1000)

    def revision_chain(self, akousma_id: str) -> list[dict[str, Any]]:
        """Return the complete revision component, oldest first.

        A component may branch; no branch is hidden or treated as consensus.
        Use :meth:`revision_heads` to inspect every leaf and
        :meth:`current_head` only when a unique head is required.
        """
        if self.get(akousma_id) is None:
            return []
        root = akousma_id
        seen: set[str] = set()
        while root not in seen:
            seen.add(root)
            row = self.conn.execute(
                "SELECT revision_of FROM akousmata WHERE akousma_id=?", (root,)
            ).fetchone()
            parent = row["revision_of"] if row else None
            if not isinstance(parent, str) or self.get(parent) is None:
                break
            root = parent

        component_ids: set[str] = set()
        stack = [root]
        while stack:
            current = stack.pop()
            if current in component_ids:
                continue
            component_ids.add(current)
            stack.extend(
                row["akousma_id"]
                for row in self.conn.execute(
                    "SELECT akousma_id FROM akousmata WHERE revision_of=?", (current,)
                ).fetchall()
            )
        placeholders = ",".join("?" for _ in component_ids)
        rows = self.conn.execute(
            f"SELECT record FROM akousmata WHERE akousma_id IN ({placeholders}) "  # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            "ORDER BY created_at ASC, akousma_id ASC",
            tuple(component_ids),
        ).fetchall()
        return [json.loads(row["record"]) for row in rows]

    def revision_heads(self, akousma_id: str) -> list[dict[str, Any]]:
        """Return every current leaf in a revision component, newest first."""
        chain = self.revision_chain(akousma_id)
        if not chain:
            return []
        component_ids = {record["akousma_id"] for record in chain}
        revised_ids = {
            target
            for record in chain
            if (target := revision_of(record)) in component_ids
        }
        return sorted(
            (record for record in chain if record["akousma_id"] not in revised_ids),
            key=lambda record: (record.get("created_at", ""), record["akousma_id"]),
            reverse=True,
        )

    def current_head(self, akousma_id: str) -> dict[str, Any] | None:
        """Return the unique revision head; reject divergent revision branches."""
        heads = self.revision_heads(akousma_id)
        if not heads:
            return None
        if len(heads) != 1:
            raise ValueError(
                f"akousma revision component for {akousma_id!r} has {len(heads)} current heads"
            )
        return heads[0]

    def parents(self, akousma_id: str) -> list[str]:
        return [
            r["parent_id"]
            for r in self.conn.execute(
                "SELECT parent_id FROM lineage_edges WHERE child_id=?", (akousma_id,)
            ).fetchall()
        ]

    def children(self, akousma_id: str) -> list[str]:
        return [
            r["child_id"]
            for r in self.conn.execute(
                "SELECT child_id FROM lineage_edges WHERE parent_id=?", (akousma_id,)
            ).fetchall()
        ]

    def ancestors(self, akousma_id: str) -> list[str]:
        seen, stack, out = {akousma_id}, list(self.parents(akousma_id)), []
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            out.append(cur)
            stack.extend(self.parents(cur))
        return out

    def descendants(self, akousma_id: str) -> list[str]:
        seen, stack, out = {akousma_id}, list(self.children(akousma_id)), []
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            out.append(cur)
            stack.extend(self.children(cur))
        return out

    # --- typed relations (kinship, not parenthood) -------------------------
    def relation_details(self, akousma_id: str) -> list[dict[str, Any]]:
        """Full authoritative relation metadata; the existing edge index stays coarse."""
        record = self.get(akousma_id)
        return record.get("lineage", {}).get("relations", []) if record else []

    def relations(self, akousma_id: str) -> list[dict[str, str]]:
        """Outgoing typed relations of a record."""
        return [
            {"type": r["rel_type"], "target_akousma_id": r["to_id"]}
            for r in self.conn.execute(
                "SELECT rel_type, to_id FROM relation_edges WHERE from_id=?", (akousma_id,)
            ).fetchall()
        ]

    def related(self, akousma_id: str, rel_type: str | None = None) -> list[dict[str, str]]:
        """All records connected to this one through typed relations, both
        directions. Incoming links are reported with direction 'incoming'."""
        if rel_type is None:
            rows = self.conn.execute(
                "SELECT from_id, rel_type, to_id FROM relation_edges WHERE from_id=? OR to_id=?",
                (akousma_id, akousma_id),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT from_id, rel_type, to_id FROM relation_edges WHERE (from_id=? OR to_id=?) AND rel_type=?",
                (akousma_id, akousma_id, rel_type),
            ).fetchall()
        out = []
        for r in rows:
            if r["from_id"] == akousma_id:
                out.append({"type": r["rel_type"], "akousma_id": r["to_id"], "direction": "outgoing"})
            else:
                out.append({"type": r["rel_type"], "akousma_id": r["from_id"], "direction": "incoming"})
        return out

    # --- library operations (akousmata navigator surface) -------------------
    def tags(self) -> list[dict[str, Any]]:
        """Distinct tags with usage counts, most used first."""
        try:
            # v0.3 fast path: let SQLite's JSON1 unnest tags instead of
            # parsing every record blob in Python (O(n) json.loads).
            rows = self.conn.execute(
                """SELECT je.value AS tag, COUNT(*) AS count
                   FROM akousmata, json_each(akousmata.record, '$.tags') AS je
                   GROUP BY je.value ORDER BY count DESC, tag ASC"""
            ).fetchall()
            return [{"tag": str(row["tag"]), "count": row["count"]} for row in rows]
        except sqlite3.OperationalError:
            counts: dict[str, int] = {}
            for row in self.conn.execute("SELECT record FROM akousmata").fetchall():
                for tag in json.loads(row["record"]).get("tags") or []:
                    counts[str(tag)] = counts.get(str(tag), 0) + 1
            return [
                {"tag": tag, "count": count}
                for tag, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
            ]

    def locations(self, *, limit: int = 10000) -> list[dict[str, Any]]:
        """Records that carry a location, newest first — the listening map's feed."""
        rows = self.conn.execute(
            """SELECT record FROM akousmata
               WHERE lat IS NOT NULL AND lon IS NOT NULL
               ORDER BY created_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [json.loads(r["record"]) for r in rows]

    def near(
        self,
        lat: float,
        lon: float,
        *,
        radius_km: float = 1.0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Located records within ``radius_km`` of a point, nearest first.
        Bounding-box prefilter on the indexed lat/lon columns, exact
        great-circle (haversine) distance in Python. Boxes that would cross
        the antimeridian fall back to a latitude-band scan."""
        dlat = radius_km / 111.32
        dlon = radius_km / (111.32 * max(math.cos(math.radians(lat)), 0.01))
        if -180.0 <= lon - dlon and lon + dlon <= 180.0:
            rows = self.conn.execute(
                """SELECT record, lat, lon FROM akousmata
                   WHERE lat IS NOT NULL AND lon IS NOT NULL
                   AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?""",
                (lat - dlat, lat + dlat, lon - dlon, lon + dlon),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT record, lat, lon FROM akousmata
                   WHERE lat IS NOT NULL AND lon IS NOT NULL
                   AND lat BETWEEN ? AND ?""",
                (lat - dlat, lat + dlat),
            ).fetchall()

        def haversine_km(row: sqlite3.Row) -> float:
            phi1, phi2 = math.radians(row["lat"]), math.radians(lat)
            dphi = math.radians(lat - row["lat"])
            dlmb = math.radians(lon - row["lon"])
            h = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2) ** 2
            return 2 * 6371.0088 * math.asin(math.sqrt(h))

        measured = ((haversine_km(row), row) for row in rows)
        scored = sorted(
            (pair for pair in measured if pair[0] <= radius_km),
            key=lambda pair: pair[0],
        )
        return [json.loads(row["record"]) for _, row in scored[:limit]]

    def changed_since(
        self,
        iso_timestamp: str,
        *,
        limit: int = 200,
        after_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Records after a durable watcher cursor.

        ``after_id`` disambiguates records sharing the same timestamp, so a
        bounded batch cannot skip siblings when more than ``limit`` records
        were captured within one clock tick. Existing callers that omit it
        retain the original strictly-after timestamp behavior.
        """
        if after_id is None:
            rows = self.conn.execute(
                "SELECT record FROM akousmata WHERE created_at>? ORDER BY created_at ASC, akousma_id ASC LIMIT ?",
                (iso_timestamp, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT record FROM akousmata
                   WHERE created_at>? OR (created_at=? AND akousma_id>?)
                   ORDER BY created_at ASC, akousma_id ASC LIMIT ?""",
                (iso_timestamp, iso_timestamp, after_id, limit),
            ).fetchall()
        return [json.loads(r["record"]) for r in rows]

    def forget_with_receipt(
        self,
        akousma_id: str,
        *,
        delete_audio: bool = False,
        actor: str = "operator",
        reason: str = "forget requested",
    ) -> dict[str, Any] | None:
        """Forget one record and return a content-free durable receipt.

        With ``delete_audio`` the content-addressed object is also removed —
        but only when no other record references the same content hash.
        Returns ``None`` when the record does not exist. Edges pointing AT the
        forgotten record are kept: absence is information, and ``verify()``
        reports them as dangling rather than erasing the trace. The receipt
        retains no summary, tags, location, audio URI, or forgotten content."""
        owns_tx = not self.conn.in_transaction
        if owns_tx:
            self.conn.execute("BEGIN IMMEDIATE")
        unlink_path: Path | None = None
        try:
            record = self.get(akousma_id)
            if record is None:
                if owns_tx and self.conn.in_transaction:
                    self.conn.rollback()
                return None
            audio_deleted = False
            shared_audio_preserved = False
            if delete_audio:
                content_hash = str(record.get("audio", {}).get("content_hash") or "")
                uri = str(record.get("audio", {}).get("uri") or "")
                others = [
                    r for r in self.conn.execute(
                        "SELECT akousma_id FROM akousmata WHERE "
                        "(content_hash=? OR json_extract(record, '$.audio.uri')=?) AND akousma_id<>?",
                        (content_hash, uri, akousma_id),
                    ).fetchall()
                ] if content_hash else [True]
                if uri.startswith("akousmata://objects/") and not others:
                    path = self.resolve_uri(uri, content_hash=content_hash)
                    if path is not None and path.exists():
                        unlink_path = path
                        audio_deleted = True
                elif uri.startswith("akousmata://objects/") and bool(others):
                    shared_audio_preserved = True
            receipt = {
                "receipt_id": new_id("fgt"),
                "contract": FORGETTING_RECEIPT_CONTRACT,
                "akousma_id": akousma_id,
                "created_at": _utc_now(),
                "actor": actor,
                "reason": reason,
                "record_deleted": True,
                "audio_deletion_requested": bool(delete_audio),
                "audio_deleted": audio_deleted,
                "shared_audio_preserved": shared_audio_preserved,
                "recovery": (
                    "The record and its unshared local audio are not recoverable from this store."
                    if audio_deleted
                    else "The record is not recoverable from this store; a shared audio object remains but is not reattached automatically."
                    if shared_audio_preserved
                    else "The record is not recoverable from this store."
                ),
            }
            self.conn.execute(
                "INSERT INTO forgetting_receipts (receipt_id, akousma_id, created_at, actor, reason, receipt) VALUES (?,?,?,?,?,?)",
                (receipt["receipt_id"], akousma_id, receipt["created_at"], actor, reason, json.dumps(receipt)),
            )
            self.conn.execute("DELETE FROM akousmata WHERE akousma_id=?", (akousma_id,))
            self.conn.execute("DELETE FROM lineage_edges WHERE child_id=?", (akousma_id,))
            self.conn.execute("DELETE FROM relation_edges WHERE from_id=?", (akousma_id,))
            self.conn.execute("DELETE FROM listener_type_index WHERE akousma_id=?", (akousma_id,))
            self.conn.execute("DELETE FROM circuit_steps WHERE akousma_id=?", (akousma_id,))
            self.conn.execute("DELETE FROM record_overlays WHERE target_akousma_id=?", (akousma_id,))
            self.conn.commit()
        except Exception:
            if owns_tx and self.conn.in_transaction:
                self.conn.rollback()
            raise
        # Unlink strictly after the SQLite transaction commits so a failed commit never
        # destroys the local audio object while leaving the record intact.
        if unlink_path is not None:
            unlink_path.unlink(missing_ok=True)
        return receipt

    def forget(
        self,
        akousma_id: str,
        *,
        delete_audio: bool = False,
        actor: str = "operator",
        reason: str = "forget requested",
    ) -> bool:
        """Backward-compatible boolean wrapper around :meth:`forget_with_receipt`."""
        return self.forget_with_receipt(
            akousma_id,
            delete_audio=delete_audio,
            actor=actor,
            reason=reason,
        ) is not None

    def forgetting_receipts(self, akousma_id: str | None = None) -> list[dict[str, Any]]:
        """Return content-free forgetting receipts, newest first."""
        if akousma_id is None:
            rows = self.conn.execute(
                "SELECT receipt FROM forgetting_receipts ORDER BY created_at DESC, receipt_id DESC"
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT receipt FROM forgetting_receipts WHERE akousma_id=? ORDER BY created_at DESC, receipt_id DESC",
                (akousma_id,),
            ).fetchall()
        return [json.loads(row["receipt"]) for row in rows]

    def forgotten(self, akousma_id: str) -> dict[str, Any] | None:
        """Return the latest forgetting receipt for an identifier, if any."""
        row = self.conn.execute(
            "SELECT receipt FROM forgetting_receipts WHERE akousma_id=? ORDER BY created_at DESC, receipt_id DESC LIMIT 1",
            (akousma_id,),
        ).fetchone()
        return json.loads(row["receipt"]) if row else None

    def auditum_view(self, akousma_id: str, *, can_read, supported_contracts) -> dict[str, Any]:
        """Read a local auditum and one-hop references after explicit host permission."""
        from .auditum_view import auditum_view
        return auditum_view(akousma_id, read_record=self.get, read_receipt=self.forgotten,
                            can_read=can_read, supported_contracts=supported_contracts)

    # --- maintenance --------------------------------------------------------
    def reindex(self) -> int:
        """Rebuild edges and derived indexes without rewriting record JSON."""
        rows = self.conn.execute("SELECT record FROM akousmata").fetchall()
        self.conn.execute("DELETE FROM lineage_edges")
        self.conn.execute("DELETE FROM relation_edges")
        self.conn.execute("DELETE FROM listener_type_index")
        for row in rows:
            record = json.loads(row["record"])
            rid = record["akousma_id"]
            for parent in record.get("lineage", {}).get("parent_akousma_ids", []):
                self.conn.execute(
                    "INSERT OR IGNORE INTO lineage_edges (child_id, parent_id) VALUES (?,?)",
                    (rid, parent),
                )
            for rel in record.get("lineage", {}).get("relations", []) or []:
                self.conn.execute(
                    "INSERT OR IGNORE INTO relation_edges (from_id, rel_type, to_id) VALUES (?,?,?)",
                    (rid, rel.get("type", "other"), rel.get("target_akousma_id", "")),
                )
            lat, lon = self._latlon(record)
            auditum_contract, listening_count, disagreement_count, honest_absence_count, route_decision_count, stop_decision_count = self._auditum_index(record)
            self.conn.execute(
                """UPDATE akousmata
                   SET lat=?, lon=?, covenant_id=?, auditum_contract=?,
                       listening_count=?, disagreement_count=?, honest_absence_count=?,
                       route_decision_count=?, stop_decision_count=?, record_class=?,
                       revision_of=?
                   WHERE akousma_id=?""",
                (
                    lat,
                    lon,
                    self._covenant_id(record),
                    auditum_contract,
                    listening_count,
                    disagreement_count,
                    honest_absence_count,
                    route_decision_count,
                    stop_decision_count,
                    record_class(record),
                    revision_of(record),
                    rid,
                ),
            )
            self._replace_listener_type_index(rid, listener_types(record))
            self._replace_circuit_index(rid, record)
        self.conn.commit()
        return len(rows)

    # --- listening circuits and run memory ----------------------------------
    def circuit_steps(
        self,
        *,
        session_id: str | None = None,
        source_key: str | None = None,
        move: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Indexed circuit steps in time order, newest last; each row names its record."""
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 5000:
            raise ValueError("limit must be an integer from 1 to 5000")
        clauses, params = [], []
        for column, value in (("session_id", session_id), ("source_key", source_key), ("move", move)):
            if value is not None:
                clauses.append(f"{column}=?")
                params.append(value)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"""SELECT * FROM (SELECT * FROM circuit_steps{where} ORDER BY at DESC, akousma_id DESC, step_id DESC LIMIT ?)
                ORDER BY at, akousma_id, step_id""",
            (*params, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def put_run_memory(self, memory: dict[str, Any], *, expected_revision: int | None) -> dict[str, Any]:
        """Store a run memory, compare-and-set on its revision.

        ``expected_revision`` is the revision the caller read (``None`` for a new run); a stale
        writer is refused rather than overwriting another fold.
        """
        from .listening_circuit import run_memory_errors

        errors = run_memory_errors(memory)
        if errors:
            raise ValueError("invalid run memory: " + "; ".join(errors))
        session_id = memory["session_id"]
        owns_tx = not self.conn.in_transaction
        if owns_tx:
            self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT revision FROM run_memories WHERE session_id=?", (session_id,)).fetchone()
            current = None if row is None else int(row["revision"])
            if current != expected_revision:
                raise ValueError(f"run memory {session_id!r} is at revision {current}, not {expected_revision}")
            if expected_revision is not None and memory["revision"] <= expected_revision:
                raise ValueError("a stored run memory only moves forward")
            self.conn.execute(
                "INSERT OR REPLACE INTO run_memories (session_id, revision, updated_at, memory) VALUES (?,?,?,?)",
                (session_id, memory["revision"], memory["updated_at"], json.dumps(memory, sort_keys=True)),
            )
            self.conn.commit()
        except Exception:
            if owns_tx and self.conn.in_transaction:
                self.conn.rollback()
            raise
        return memory

    def run_memory(self, session_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT memory FROM run_memories WHERE session_id=?", (session_id,)).fetchone()
        return None if row is None else json.loads(row["memory"])

    def run_memories(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Summaries of stored run memories, most recently updated first."""
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer from 1 to 1000")
        out = []
        for row in self.conn.execute(
            "SELECT memory FROM run_memories ORDER BY updated_at DESC, session_id LIMIT ?", (limit,)
        ):
            memory = json.loads(row["memory"])
            out.append({
                "session_id": memory["session_id"],
                "started_at": memory["started_at"],
                "updated_at": memory["updated_at"],
                "revision": memory["revision"],
                "windows": memory["totals"]["windows"],
                "steps": memory["totals"]["steps"],
                "sources": len(memory["sources"]),
                "current_source": memory.get("current_source"),
            })
        return out

    def verify(self) -> dict[str, list[str]]:
        """Integrity report — the archive of absence. Dangling links and missing
        audio are reported, never silently discarded: a dead record is still
        lineage information."""
        report: dict[str, list[str]] = {
            "dangling_parents": [],
            "dangling_relations": [],
            "dangling_revisions": [],
            "missing_audio": [],
            "invalid_records": [],
            "invalid_forgetting_receipts": [],
        }
        ids = {r["akousma_id"] for r in self.conn.execute("SELECT akousma_id FROM akousmata").fetchall()}
        for row in self.conn.execute("SELECT record FROM akousmata").fetchall():
            record = json.loads(row["record"])
            rid = record["akousma_id"]
            errors = validation_errors(record)
            if errors:
                report["invalid_records"].append(f"{rid}: {errors[0]}")
            for parent in record.get("lineage", {}).get("parent_akousma_ids", []):
                if parent not in ids:
                    report["dangling_parents"].append(f"{rid} -> {parent}")
            for rel in record.get("lineage", {}).get("relations", []) or []:
                target = rel.get("target_akousma_id", "")
                if target not in ids:
                    report["dangling_relations"].append(f"{rid} -[{rel.get('type', 'other')}]-> {target}")
            revised = revision_of(record)
            if revised is not None and revised not in ids:
                report["dangling_revisions"].append(f"{rid} -> {revised}")
            if not errors and revised in ids and "earworm_transformation_graph" in record.get("extensions", {}):
                from .graph_records import graph_revision_errors
                graph_errors = graph_revision_errors(record, self.get(revised))
                if graph_errors:
                    report["invalid_records"].append(f"{rid}: {graph_errors[0]}")
            uri = record.get("audio", {}).get("uri", "")
            if uri.startswith("akousmata://objects/"):
                path = self.resolve_uri(uri, content_hash=(record.get("audio") or {}).get("content_hash"))
                if path is None or not path.exists():
                    report["missing_audio"].append(f"{rid}: {uri}")
        forbidden_receipt_fields = {"record", "audio", "summary", "tags", "location", "subject", "content_hash", "uri"}
        for row in self.conn.execute("SELECT receipt_id, receipt FROM forgetting_receipts").fetchall():
            receipt = json.loads(row["receipt"])
            if receipt.get("contract") != FORGETTING_RECEIPT_CONTRACT or forbidden_receipt_fields.intersection(receipt):
                report["invalid_forgetting_receipts"].append(str(row["receipt_id"]))
        return report

    def close(self) -> None:
        self.conn.close()

    # --- append-only record overlays (Rule 7 immutable base receipt) --------
    def record_sha256(self, akousma_id: str) -> str | None:
        """Return canonical SHA-256 hex digest of the stored immutable record JSON."""
        from .auditum_bridge import canonical_legacy_sha256

        record = self.get(akousma_id)
        return canonical_legacy_sha256(record) if record is not None else None

    def append_overlay(
        self,
        akousma_id: str,
        *,
        kind: str,
        payload: dict[str, Any],
        actor: str = "operator",
        reason: str | None = None,
        parent_overlay_ids: Iterable[str] | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Append an immutable overlay targeting an existing akousma without mutating akousmata.record."""
        from copy import deepcopy
        from auditum.jcs import sha256_jcs

        from .auditum_bridge import _nonfinite, canonical_legacy_sha256

        if kind not in OVERLAY_KINDS:
            raise ValueError(f"append_overlay: unknown kind {kind!r}. Valid kinds: {', '.join(OVERLAY_KINDS)}")
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("append_overlay: actor must be a non-empty string")
        if not isinstance(payload, dict) or _nonfinite(payload):
            raise ValueError("append_overlay: payload must be a finite JSON object")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError("append_overlay: reason must be a non-empty string when provided")

        owns_tx = not self.conn.in_transaction
        if owns_tx:
            self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self.forgotten(akousma_id) is not None:
                raise ValueError(f"akousma {akousma_id!r} has a forgetting receipt and cannot accept overlays")
            base = self.get(akousma_id)
            if base is None:
                raise ValueError(f"akousma {akousma_id!r} not found in store")

            target_sha = canonical_legacy_sha256(base)
            existing_rows = self.conn.execute(
                "SELECT overlay_id, parent_overlay_ids FROM record_overlays WHERE target_akousma_id=?",
                (akousma_id,),
            ).fetchall()
            existing_ids = {row["overlay_id"] for row in existing_rows}

            if parent_overlay_ids is None:
                referenced: set[str] = set()
                for row in existing_rows:
                    referenced.update(json.loads(row["parent_overlay_ids"]))
                parents = sorted(existing_ids - referenced)
            else:
                parents = sorted({str(pid) for pid in parent_overlay_ids})
                unknown_parents = set(parents) - existing_ids
                if unknown_parents:
                    raise ValueError(
                        f"append_overlay: unknown parent_overlay_ids for {akousma_id!r}: {sorted(unknown_parents)}"
                    )

            ts = created_at or _utc_now()
            overlay_body: dict[str, Any] = {
                "contract": OVERLAY_CONTRACT,
                "target_akousma_id": akousma_id,
                "target_record_sha256": target_sha,
                "parent_overlay_ids": parents,
                "kind": kind,
                "created_at": ts,
                "actor": actor.strip(),
                "payload": deepcopy(payload),
            }
            if reason is not None:
                overlay_body["reason"] = reason.strip()

            overlay_id = sha256_jcs(overlay_body)
            self.conn.execute(
                """INSERT OR IGNORE INTO record_overlays
                   (overlay_id, target_akousma_id, target_record_sha256, parent_overlay_ids,
                    kind, created_at, actor, reason, payload_json)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    overlay_id,
                    akousma_id,
                    target_sha,
                    json.dumps(parents),
                    kind,
                    ts,
                    actor.strip(),
                    reason.strip() if reason is not None else None,
                    json.dumps(payload, sort_keys=True),
                ),
            )
            if owns_tx:
                self.conn.commit()
        except Exception:
            if owns_tx and self.conn.in_transaction:
                self.conn.rollback()
            raise

        return {"overlay_id": overlay_id, **overlay_body}

    def list_overlays(self, akousma_id: str, *, kind: str | None = None) -> list[dict[str, Any]]:
        """Return append-only overlays for an akousma in chronological order."""
        if kind is not None and kind not in OVERLAY_KINDS:
            raise ValueError(f"list_overlays: unknown kind {kind!r}")
        if kind is None:
            rows = self.conn.execute(
                """SELECT overlay_id, target_akousma_id, target_record_sha256, parent_overlay_ids,
                          kind, created_at, actor, reason, payload_json
                   FROM record_overlays
                   WHERE target_akousma_id=?
                   ORDER BY created_at ASC, overlay_id ASC""",
                (akousma_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT overlay_id, target_akousma_id, target_record_sha256, parent_overlay_ids,
                          kind, created_at, actor, reason, payload_json
                   FROM record_overlays
                   WHERE target_akousma_id=? AND kind=?
                   ORDER BY created_at ASC, overlay_id ASC""",
                (akousma_id, kind),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item: dict[str, Any] = {
                "overlay_id": row["overlay_id"],
                "contract": OVERLAY_CONTRACT,
                "target_akousma_id": row["target_akousma_id"],
                "target_record_sha256": row["target_record_sha256"],
                "parent_overlay_ids": json.loads(row["parent_overlay_ids"]),
                "kind": row["kind"],
                "created_at": row["created_at"],
                "actor": row["actor"],
                "payload": json.loads(row["payload_json"]),
            }
            if row["reason"] is not None:
                item["reason"] = row["reason"]
            out.append(item)
        return out

    def effective_record(self, akousma_id: str) -> dict[str, Any] | None:
        """Compute the non-destructive effective view by folding append-only overlays over get(akousma_id).

        Overlays are folded in causal topological order (``parent_overlay_ids``, tie-breaking
        on ``(created_at, overlay_id)``). ``store.get(akousma_id)`` always returns the untouched
        original immutable record.
        """
        base = self.get(akousma_id)
        if base is None:
            return None
        return _fold_overlays(base, self.list_overlays(akousma_id))

    # --- unified .auditum archive index (Tier 0 external + SFL profile) -----
    def _auditum_tombstone_registry(self) -> dict[str, dict[str, list[str]]]:
        """Collect forgetting tombstones across stored .auditum archives for monotonic enforcement."""
        registry: dict[str, dict[str, set[str]]] = {}
        for row in self.conn.execute("SELECT genesis_id, summary_json FROM auditum_records").fetchall():
            summary = json.loads(row["summary_json"])
            tombstones = summary.get("forgetting_tombstones") or []
            if not tombstones:
                continue
            bucket = registry.setdefault(
                row["genesis_id"],
                {"pruned_layer_ids": set(), "pruned_media_sha256": set(), "pruned_disclosure_ids": set()},
            )
            for item in tombstones:
                bucket["pruned_layer_ids"].update(item.get("pruned_layer_ids") or [])
                bucket["pruned_media_sha256"].update(item.get("pruned_media_sha256") or [])
                bucket["pruned_disclosure_ids"].update(item.get("pruned_disclosure_ids") or [])
        return {
            gid: {k: sorted(v) for k, v in bag.items()}
            for gid, bag in registry.items()
        }

    def _store_auditum_bytes(self, data: bytes) -> tuple[str, Path]:
        digest = sha256(data).hexdigest()
        shard = self.auditum_dir / digest[:2]
        dest = shard / f"{digest}.auditum"
        if any(p.is_symlink() for p in (self.auditum_dir, shard, dest)):
            raise ValueError("The auditum storage path must not contain a symlink")
        shard.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            if sha256(dest.read_bytes()).hexdigest() != digest:
                raise ValueError("Existing auditum object content differs from its digest")
            return digest, dest
        staged = None
        try:
            with tempfile.NamedTemporaryFile(mode="w+b", prefix=".auditum-", dir=shard, delete=False) as fp:
                staged = Path(fp.name)
                fp.write(data)
                fp.flush()
                os.fsync(fp.fileno())
            try:
                os.link(staged, dest)
            except FileExistsError:
                if sha256(dest.read_bytes()).hexdigest() != digest:
                    raise ValueError("Existing auditum object content differs from its digest")
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
        return digest, dest

    def put_auditum(
        self,
        path_or_bytes: Path | str | bytes,
        *,
        verify_signatures: bool = False,
        import_akousma: bool = False,
    ) -> dict[str, Any]:
        """Verify, enforce monotonic forgetting tombstones, store, and index a .auditum archive."""
        import auditum as auditum_pkg

        from .auditum_bridge import auditum_summary_for_index, auditum_to_akousma

        if isinstance(path_or_bytes, bytes):
            raw_bytes = path_or_bytes
        else:
            src = Path(path_or_bytes)
            if src.is_dir():
                with tempfile.TemporaryDirectory(prefix="akousma-pack-") as tmp_str:
                    packed_tmp = Path(tmp_str) / "packed.auditum"
                    auditum_pkg.pack(src, packed_tmp, overwrite=True, verify_signatures=verify_signatures)
                    raw_bytes = packed_tmp.read_bytes()
            else:
                raw_bytes = src.read_bytes()

        # Check forgetting receipts and existing tombstones BEFORE admitting the archive
        registry = self._auditum_tombstone_registry()
        summary = auditum_summary_for_index(
            raw_bytes,
            verify_signatures=verify_signatures,
            registry=registry,
        )

        forgotten_ids = {r["akousma_id"] for r in self.forgetting_receipts()}
        genesis_id = summary["genesis_id"]
        if genesis_id in forgotten_ids:
            raise ValueError(f"Auditum {genesis_id!r} has a forgetting receipt and cannot be resurrected")
        if summary["akousma_id"] and summary["akousma_id"] in forgotten_ids:
            raise ValueError(
                f"Auditum references forgotten akousma {summary['akousma_id']!r} and cannot be resurrected"
            )
        for lid in summary["logical_ids"]:
            if isinstance(lid, str) and lid.startswith("urn:sfl:akousma:"):
                aid = lid.removeprefix("urn:sfl:akousma:")
                if aid in forgotten_ids:
                    raise ValueError(f"Auditum logical_id {lid!r} references forgotten akousma and cannot be resurrected")
        # Also block re-import of any pruned layer/genesis across stored forgetting tombstones
        for reg_bag in registry.values():
            if genesis_id in reg_bag["pruned_layer_ids"]:
                raise ValueError(f"Auditum genesis {genesis_id!r} is pruned by a forgetting tombstone and cannot be resurrected")

        archive_sha, dest = self._store_auditum_bytes(raw_bytes)
        rel_path = dest.relative_to(self.root).as_posix()
        summary["archive_sha256"] = archive_sha
        summary["archive_path"] = rel_path

        owns_tx = not self.conn.in_transaction
        if owns_tx:
            self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                """INSERT OR REPLACE INTO auditum_records
                   (genesis_id, head_ids_json, profiles_json, projection, created_at, subject,
                    logical_ids_json, akousma_id, is_sfl_akousma, pruning, has_disputes,
                    has_absences, archive_sha256, archive_path, summary_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    genesis_id,
                    json.dumps(summary["head_ids"]),
                    json.dumps(summary["profiles"]),
                    summary["projection"],
                    summary["created_at"],
                    summary["subject"],
                    json.dumps(summary["logical_ids"]),
                    summary["akousma_id"],
                    1 if summary["is_sfl_akousma"] else 0,
                    summary["pruning"],
                    1 if summary["has_disputes"] else 0,
                    1 if summary["has_absences"] else 0,
                    archive_sha,
                    rel_path,
                    json.dumps(summary, sort_keys=True),
                ),
            )
            if owns_tx:
                self.conn.commit()
        except Exception:
            if owns_tx and self.conn.in_transaction:
                self.conn.rollback()
            raise

        if import_akousma and summary["is_sfl_akousma"]:
            rec = auditum_to_akousma(raw_bytes, verify_signatures=verify_signatures, registry=registry)
            if self.get(rec["akousma_id"]) is None:
                # Store embedded audio bytes into content-addressed objects/ if present
                for m in summary["media"]:
                    if m.get("status") == "embedded" and "sha256" in m and "path" in m:
                        sl = auditum_pkg.locate_media_slice(dest, m["sha256"])
                        if sl is not None:
                            audio_bytes = raw_bytes[sl.data_start : sl.data_end]
                            ext = m["path"].rsplit(".", 1)[-1].lower() if "." in m["path"] else "wav"
                            uri = self.put_audio(audio_bytes, ext=ext)
                            if isinstance(rec.get("audio"), dict):
                                rec["audio"]["uri"] = uri
                self.put(rec)

        return summary

    def get_auditum(self, genesis_id: str) -> dict[str, Any] | None:
        """Return indexed metadata summary for a stored .auditum archive by genesis_id."""
        row = self.conn.execute(
            "SELECT summary_json, archive_path, archive_sha256 FROM auditum_records WHERE genesis_id=?",
            (genesis_id,),
        ).fetchone()
        if row is None:
            return None
        summary = json.loads(row["summary_json"])
        summary["archive_path"] = row["archive_path"]
        summary["archive_sha256"] = row["archive_sha256"]
        return summary

    def read_auditum_bytes(self, genesis_id: str) -> bytes | None:
        """Read and verify the stored packed .auditum bytes for a genesis_id."""
        row = self.conn.execute(
            "SELECT archive_path, archive_sha256 FROM auditum_records WHERE genesis_id=?",
            (genesis_id,),
        ).fetchone()
        if row is None:
            return None
        full = (self.root / row["archive_path"]).resolve()
        if not full.is_relative_to(self.auditum_dir.resolve()) or full.is_symlink() or not full.is_file():
            return None
        data = full.read_bytes()
        if sha256(data).hexdigest() != row["archive_sha256"]:
            raise ValueError(f"Stored .auditum archive {genesis_id!r} failed SHA-256 verification")
        return data

    def list_auditums(
        self,
        *,
        profile: str | None = None,
        projection: str | None = None,
        is_sfl_akousma: bool | None = None,
        akousma_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List indexed .auditum records (external Tier 0 and SFL-profiled), newest first."""
        if offset < 0:
            raise ValueError("list_auditums: offset must be nonnegative")
        clauses: list[str] = []
        args: list[Any] = []
        if projection is not None:
            clauses.append("projection=?")
            args.append(projection)
        if is_sfl_akousma is not None:
            clauses.append("is_sfl_akousma=?")
            args.append(1 if is_sfl_akousma else 0)
        if akousma_id is not None:
            clauses.append("akousma_id=?")
            args.append(akousma_id)
        if profile is not None:
            clauses.append("EXISTS (SELECT 1 FROM json_each(auditum_records.profiles_json) AS je WHERE je.value=?)")
            args.append(profile)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        args.extend((limit, offset))
        rows = self.conn.execute(
            f"SELECT summary_json, archive_path, archive_sha256 FROM auditum_records {where} "
            "ORDER BY created_at DESC, genesis_id DESC LIMIT ? OFFSET ?",
            args,
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            summary = json.loads(row["summary_json"])
            summary["archive_path"] = row["archive_path"]
            summary["archive_sha256"] = row["archive_sha256"]
            out.append(summary)
        return out

    def export_record_as_auditum(
        self,
        akousma_id: str,
        output_path: Path | str | None = None,
        *,
        apply_overlays: bool = True,
        **kwargs: Any,
    ) -> Path | bytes:
        """Export a stored akousma (preserving immutable base + append-only overlays) as a verified .auditum."""
        from .auditum_bridge import akousma_to_auditum

        base = self.get(akousma_id)
        if base is None:
            raise ValueError(f"akousma {akousma_id!r} not found in store")
        overlays = _topo_sort_overlays(self.list_overlays(akousma_id)) if apply_overlays else []
        return akousma_to_auditum(
            base,
            store=self,
            output_path=output_path,
            overlays=overlays,
            **kwargs,
        )

    def forget_auditum(
        self,
        genesis_id: str,
        *,
        actor: str = "operator",
        reason: str = "forget requested",
    ) -> dict[str, Any] | None:
        """Forget an indexed .auditum archive and write a content-free non-resurrection receipt."""
        owns_tx = not self.conn.in_transaction
        if owns_tx:
            self.conn.execute("BEGIN IMMEDIATE")
        unlink_path: Path | None = None
        try:
            row = self.conn.execute(
                "SELECT archive_path FROM auditum_records WHERE genesis_id=?",
                (genesis_id,),
            ).fetchone()
            if row is None:
                if owns_tx and self.conn.in_transaction:
                    self.conn.rollback()
                return None
            others = self.conn.execute(
                "SELECT genesis_id FROM auditum_records WHERE archive_path=? AND genesis_id<>?",
                (row["archive_path"], genesis_id),
            ).fetchall()
            if not others:
                candidate = (self.root / row["archive_path"]).resolve()
                if candidate.is_relative_to(self.auditum_dir.resolve()) and not candidate.is_symlink():
                    unlink_path = candidate
            receipt = {
                "receipt_id": new_id("fgt"),
                "contract": FORGETTING_RECEIPT_CONTRACT,
                "akousma_id": genesis_id,
                "created_at": _utc_now(),
                "actor": actor,
                "reason": reason,
                "record_deleted": True,
                "audio_deletion_requested": False,
                "audio_deleted": False,
                "shared_audio_preserved": False,
                "recovery": "The Auditum archive is not recoverable from this store.",
            }
            self.conn.execute(
                "INSERT INTO forgetting_receipts (receipt_id, akousma_id, created_at, actor, reason, receipt) VALUES (?,?,?,?,?,?)",
                (receipt["receipt_id"], genesis_id, receipt["created_at"], actor, reason, json.dumps(receipt)),
            )
            self.conn.execute("DELETE FROM auditum_records WHERE genesis_id=?", (genesis_id,))
            if owns_tx:
                self.conn.commit()
        except Exception:
            if owns_tx and self.conn.in_transaction:
                self.conn.rollback()
            raise
        if unlink_path is not None:
            unlink_path.unlink(missing_ok=True)
        return receipt

    def __enter__(self) -> "AkousmataStore":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


__all__ = [
    "SCHEMA_VERSION",
    "AUDITUM_CONTRACT",
    "LEGACY_AUDITUM_CONTRACT",
    "FORGETTING_RECEIPT_CONTRACT",
    "OVERLAY_CONTRACT",
    "OVERLAY_KINDS",
    "RELATION_TYPES",
    "PIPELINE_EFFECTS",
    "LOCATION_SOURCES",
    "CAPTURE_DIRECTIONS",
    "AUDITUM_LISTENER_TYPES",
    "AUDITUM_ABSENCE_KINDS",
    "AUDITUM_DISAGREEMENT_STATUSES",
    "AUDITUM_ACTION_STATUSES",
    "AUDITUM_DECISION_GATES",
    "AUDITUM_DECISION_OUTCOMES",
    "RECORD_CLASSES",
    "new_id",
    "load_schema",
    "validation_errors",
    "is_valid",
    "listener_types",
    "record_class",
    "revision_of",
    "new_akousma",
    "relation",
    "add_listening",
    "location",
    "capture",
    "covenant",
    "route_decision",
    "auditum",
    "default_store_path",
    "AkousmataStore",
]
