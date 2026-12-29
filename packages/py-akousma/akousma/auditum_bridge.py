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

import base64
import binascii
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
from itertools import islice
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
LEGACY_CANONICALIZATION = "rfc8785-jcs"
HISTORICAL_CANONICALIZATION = "python-json-sort-keys"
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
    "human_akousma_id",
    "owner_listener_id",
    "withheld_transcript",
    "transcript",
    "transcription",
    "transcript_text",
    "transcript_withheld",
    "covenant_prose",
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
    """Portable source identity used in newly written profiles and overlays."""
    return sha256_jcs_hex(record)


def _historical_sha256(record: dict[str, Any]) -> str:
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


_AUDIO_FORMAT = (
    r"(?:wav|wave|flac|mp3|ogg|oga|opus|webm|weba|vorbis|m4a|m4b|aac|aiff|aif|aifc|caf|mp4|"
    r"mka|mkv|alac|pcm(?:[_-]?[suf]\d{1,2}(?:le|be)?)?|amr|wma|audio|sound|clip|recording|sample)"
)
_BINARY_TOKEN = r"(?:base[_-]?64|b64|bytes|data|blob|payload|raw|encoded|inline|content|buf|buffer|samples)"
_AUDIO_FIELD = re.compile(
    rf"(?<![a-z0-9])(?:{_AUDIO_FORMAT}[^a-z0-9]*{_BINARY_TOKEN}|{_BINARY_TOKEN}[^a-z0-9]*{_AUDIO_FORMAT})(?=$|[./:])",
    re.IGNORECASE | re.ASCII,
)
_INLINE_AUDIO = re.compile(r"data:(?:audio/|(?:video/webm|application/ogg)(?=[;,\s]|$))", re.IGNORECASE)
_BASE64_URI = re.compile(r"^\s*data:[^,\s]*;base64,", re.IGNORECASE)
_BASE64_STD = re.compile(r"[a-zA-Z0-9+/]+={0,2}")
_BASE64_URL = re.compile(r"[a-zA-Z0-9_-]+={0,2}")
_MEDIA_SIGNATURES = (
    b"fLaC", b"OggS", b"OpusHead", b"ID3",
    b"\x1a\x45\xdf\xa3", b"caff", b"#!AMR\n", b"#!AMR-WB\n",
    b".snd", b"wvpk", b"MAC ", b"Creative Voice File\x1a",
    bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c"),
    bytes.fromhex("726966662e91cf11a5d628db04c10000"),
)
_MEDIA_BRANDS = {
    b"M4A ", b"M4B ", b"M4P ", b"mp41", b"mp42", b"isom", b"iso2",
    b"qt  ", b"alac", b"f4a ", b"f4b ",
}


def _audio_field(key, value=None):
    if not isinstance(key, str):
        return False
    # Include qualified names and historically accepted punctuation variants.
    return (
        key.casefold() == "pcm" or (key == "samples" and isinstance(value, list))
        or bool(_AUDIO_FIELD.search(key))
        or bool(_AUDIO_FIELD.fullmatch(re.sub(r"[^a-z0-9]", "", key.lower())))
    )


def _is_mpeg_or_adts_header(prefix: bytes) -> bool:
    if len(prefix) < 16 or prefix[0] != 0xFF or (prefix[1] & 0xE0) != 0xE0:
        return False
    b1, b2 = prefix[1], prefix[2]
    version_id = (b1 >> 3) & 0x03  # 0=MPEG-2.5, 1=reserved, 2=MPEG-2, 3=MPEG-1
    layer = (b1 >> 1) & 0x03       # 0=ADTS (for MPEG-2/4), 1=III, 2=II, 3=I
    if version_id == 1:
        return False
    if layer == 0:
        # ADTS AAC (ISO/IEC 13818-7): 12-bit sync 0xFFF, sampling_frequency_index 0..12
        return version_id in (2, 3) and ((b2 >> 2) & 0x0F) < 13
    # MPEG Audio (ISO/IEC 11172-3 / 13818-3): invalid bitrate_index=15, reserved sample_rate_index=3
    bitrate_idx = (b2 >> 4) & 0x0F
    sample_rate_idx = (b2 >> 2) & 0x03
    return bitrate_idx != 0x0F and sample_rate_idx != 0x03


def _media_header(prefix: bytes) -> bool:
    if len(prefix) < 16:
        return False
    return (
        prefix.startswith(_MEDIA_SIGNATURES)
        or _is_mpeg_or_adts_header(prefix)
        or (prefix[:4] in (b"RIFF", b"RIFX", b"RF64", b"BW64") and prefix[8:12] == b"WAVE")
        or (prefix[:4] == b"FORM" and prefix[8:12] in (b"AIFF", b"AIFC"))
        or (prefix[4:8] == b"ftyp" and (prefix[8:12] in _MEDIA_BRANDS or prefix[8:11] in (b"3gp", b"3g2")))
    )


def _audio_string(value):
    if not isinstance(value, str):
        return False
    if _INLINE_AUDIO.search(value):
        return True
    if len(value) < 22 or (len(value) == 64 and _SHA256_HEX_RE.fullmatch(value.lower())):
        return False
    # A generic MIME type (e.g. application/octet-stream) needs the same sniff.
    if uri := _BASE64_URI.match(value):
        value = value[uri.end():]
    # Decode at most 48 bytes. Only scan the complete encoding for validity
    # after a signature matches, without decoding a second copy of the stream.
    prefix = value[:64]
    if re.search(r"\s", prefix):
        prefix = "".join(islice((c for c in value if not c.isspace()), 64))
    has_std = "+" in prefix or "/" in prefix
    has_url = "-" in prefix or "_" in prefix
    if has_std and has_url:
        return False
    padded = prefix + "=" * (-len(prefix) % 4)
    try:
        header = (
            base64.b64decode(padded, altchars=b"-_", validate=True)
            if has_url
            else base64.b64decode(padded, validate=True)
        )
    except (ValueError, binascii.Error):
        return False
    if not _media_header(header):
        return False
    token = re.sub(r"\s+", "", value)
    if len(token) % 4 == 1 or (token.endswith("=") and len(token) % 4 != 0):
        return False
    if has_url:
        return bool(_BASE64_URL.fullmatch(token))
    if has_std:
        return bool(_BASE64_STD.fullmatch(token))
    return bool(_BASE64_STD.fullmatch(token) or _BASE64_URL.fullmatch(token))


def is_inline_audio_entry(key: str, value: Any) -> bool:
    """Classify one field by its label or its direct value, without walking children."""
    return _audio_field(key, value) or _audio_string(value)


def _inline_field(parent, key, value):
    if is_inline_audio_entry(key, value):
        return True
    if key != "value":
        return False
    # Overlays and detached disclosures may store the field label separately.
    labels = [parent.get("key"), parent.get("namespace")]
    if isinstance(parent.get("path"), list):
        labels.extend(parent["path"])
    return any(_audio_field(k, value) for k in labels)


def has_inline_audio_payload(value: Any) -> bool:
    """Detect inline media in JSON, including arrays, overlays and detached disclosures."""
    if isinstance(value, dict):
        return any(
            _audio_string(key) or _inline_field(value, key, item)
            or (isinstance(item, (dict, list)) and has_inline_audio_payload(item))
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(has_inline_audio_payload(item) for item in value)
    return _audio_string(value)


def _split_inline_audio(root):
    """Remove inline sound before private fields, DSP features or prose are derived."""
    entries = []

    def visit(value, path):
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                child = [*path, key]
                if _audio_string(key):
                    raise ValueError("Inline audio cannot be used as a field name")
                if _inline_field(value, key, item):
                    entries.append({"path": child, "value": item})
                else:
                    out[key] = visit(item, child)
            return out
        if isinstance(value, list):
            out = []
            for index, item in enumerate(value):
                child = [*path, str(index)]
                if _audio_string(item):
                    entries.append({"path": child, "value": item})
                    out.append("")  # Keep all subsequent list paths stable.
                else:
                    out.append(visit(item, child))
            return out
        return value

    return visit(root, []), entries


def _restore_inline_audio(record, entries):
    for entry in entries:
        path, value = entry["path"], entry["value"]
        if not isinstance(path, list) or not path or not all(isinstance(p, str) for p in path):
            raise ValueError("Invalid inline audio path")
        parent = record
        for part in path[:-1]:
            if isinstance(parent, list) and part.isdecimal() and int(part) < len(parent):
                parent = parent[int(part)]
            elif isinstance(parent, dict) and part in parent:
                parent = parent[part]
            else:
                raise ValueError("Missing inline audio parent")
        key = path[-1]
        if isinstance(parent, dict) and key not in parent and _inline_field(parent, key, value):
            parent[key] = deepcopy(value)
        elif (isinstance(parent, list) and key.isdecimal() and int(key) < len(parent)
              and parent[int(key)] == "" and _audio_string(value)):
            parent[int(key)] = value
        else:
            raise ValueError("Invalid inline audio binding")


_PRIVATE_SCOPE_VALUES = frozenset({"private", "owner_local", "restricted", "incognito"})
_PRIVATE_SCOPE_FIELDS = ("privacy", "visibility", "disclosure", "audience", "scope")
_PRIVATE_ACCOUNT_KEYS = frozenset({
    "notes", "note", "place", "listener_id", "actor", "attributed_to",
    "summary", "subject", "heard_at", "listener_name",
    "listening_mode", "akouo_mode", "mode", "modes", "apparatus",
    "input_rendition", "telemetry", "listening_profile", "reading_convention",
    "orientation_sha256", "context_policy", "context_layer_ids", "context_listening_ids",
    "claim_permissions", "listening_claims", "view",
    "provider_id", "model_id", "requested_model_id", "deployment_id", "revision",
    "runtime_backend", "weights_sha256", "input_sha256", "prompt_sha256", "aperture_hz",
    "prompt", "caption", "brief", "main_reading", "device", "capture_conditions",
    "embedding", "embedding_vector", "embeddings",
})
_VALID_REPRESENTATION_FORMS = frozenset({
    "waveform", "spectrogram", "mel_spectrogram", "transcript", "features", "symbolic", "other",
})
_VALID_BINDING_BASES = frozenset({"verified", "unknown"})
_VALID_TELEMETRY_STATUSES = frozenset({"complete", "abstained", "failed", "cancelled"})
_VALID_MODE_FAMILIES = frozenset({
    "perceptual_morphological",
    "signal_material_machine",
    "semantic_vocal_symbolic",
    "ecological_mediated_lineage",
    "critical_evidentiary_sovereign",
})
_VALID_MODE_ROLES = frozenset({
    "solo", "primary", "secondary", "corrective", "comparative", "archival", "governance", "other",
})
_VALID_CAUSAL_SITUATIONS = frozenset({
    "visualized_identified", "acousmatic_contextual", "acousmatic_unidentified", "causal_vagueness",
})
_VALID_TIER_CATEGORIES = frozenset({
    "signal_measurement",
    "spectral_morphology",
    "temporal_rhythm",
    "pitch_harmony",
    "source_causality",
    "voice_speech",
    "spatial_field",
    "affect_embodiment",
    "mediation_apparatus",
    "ecology_context",
    "semantic_symbolic",
    "aesthetic_evaluation",
    "memory_lineage",
    "governance_absence",
    "undetermined_limits",
    "other",
})
_AKOUO_MODE_TO_FAMILY: dict[str, str] = {
    "acoulogical-object": "perceptual_morphological",
    "musical-aesthetic": "perceptual_morphological",
    "embodied-affective": "perceptual_morphological",
    "audiovisual-scenic": "perceptual_morphological",
    "signal-inspection": "signal_material_machine",
    "material-event": "signal_material_machine",
    "agent-native": "signal_material_machine",
    "voice-speech": "semantic_vocal_symbolic",
    "symbolic-fictional": "semantic_vocal_symbolic",
    "ecological-posthuman": "ecological_mediated_lineage",
    "transductive-media": "ecological_mediated_lineage",
    "memory-lineage": "ecological_mediated_lineage",
    "forensic-archival": "critical_evidentiary_sovereign",
    "critical-political": "critical_evidentiary_sovereign",
    "accessibility-normative": "critical_evidentiary_sovereign",
    "corpus": "critical_evidentiary_sovereign",
    "sovereign": "critical_evidentiary_sovereign",
}
_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_MAX_SAFE_INT = 9007199254740991


def _safe_nonneg_float(
    value: Any,
    *,
    scale: float = 1.0,
    ndigits: int | None = None,
) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value) * scale
    except OverflowError:
        return None
    if not math.isfinite(out) or out < 0.0:
        return None
    if ndigits is not None:
        out = round(out, ndigits)
        if not math.isfinite(out) or out < 0.0:
            return None
    return out


def _is_private_or_restricted_scope(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    for key in _PRIVATE_SCOPE_FIELDS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip().lower() in _PRIVATE_SCOPE_VALUES:
            return True
    return obj.get("private") is True or obj.get("restricted") is True


def _is_private_record_root(record: Any) -> bool:
    if not isinstance(record, dict):
        return False
    if _is_private_or_restricted_scope(record):
        return True
    app = (record.get("extensions") or {}).get("akousmata.app")
    human = app.get("human_record") if isinstance(app, dict) else None
    if _is_private_or_restricted_scope(app) or _is_private_or_restricted_scope(human):
        return True
    manual = bool(human) or "human.note" in (record.get("listening") or {})
    return manual and blocks_untyped_prose(retained_covenant(record))


def _is_private_namespace(ns: str, entry: Any) -> bool:
    if not isinstance(ns, str):
        return False
    if ns in _PRIVATE_FIELD_NAMES or ns.startswith(("_private", "private.")):
        return True
    if not isinstance(entry, dict):
        return False
    if _is_private_or_restricted_scope(entry):
        return True
    payload = entry.get("payload")
    return isinstance(payload, dict) and _is_private_or_restricted_scope(payload)


def _is_private_listening_item(
    item: Any,
    private_namespaces: set[str] | frozenset[str],
    private_account: bool = False,
) -> bool:
    if not isinstance(item, dict):
        return False
    if private_account or _is_private_or_restricted_scope(item):
        return True
    ns = item.get("report_namespace")
    if isinstance(ns, str) and (ns in private_namespaces or _is_private_namespace(ns, {})):
        return True
    return False


def _overlay_has_private_scope(
    obj: Any,
    private_namespaces: set[str] | frozenset[str] = frozenset(),
) -> bool:
    if isinstance(obj, dict):
        if _is_private_or_restricted_scope(obj):
            return True
        for ns_key in ("namespace", "report_namespace", "key"):
            ns_val = obj.get(ns_key)
            if isinstance(ns_val, str) and (
                ns_val in private_namespaces
                or ns_val in _PRIVATE_FIELD_NAMES
                or ns_val.startswith(("_private", "private."))
            ):
                return True
        return any(_overlay_has_private_scope(v, private_namespaces) for v in obj.values())
    if isinstance(obj, list):
        return any(_overlay_has_private_scope(item, private_namespaces) for item in obj)
    return False


def _valid_range_pair(value: Any) -> tuple[float, float] | None:
    if not isinstance(value, list) or len(value) != 2:
        return None
    s = _safe_nonneg_float(value[0])
    e = _safe_nonneg_float(value[1])
    if s is None or e is None or s > e:
        return None
    return s, e


def _validate_relation_ranges_in_payload(payload: Any) -> None:
    """Reject malformed sub-clip time ranges before projection or export."""
    if isinstance(payload, dict):
        for rng_key in ("source_time_range_ms", "target_time_range_ms"):
            if rng_key in payload:
                if _valid_range_pair(payload[rng_key]) is None:
                    raise ValueError(
                        f"Invalid {rng_key}: expected finite [start_ms, end_ms] with 0 <= start <= end"
                    )
        for v in payload.values():
            _validate_relation_ranges_in_payload(v)
    elif isinstance(payload, list):
        for item in payload:
            _validate_relation_ranges_in_payload(item)


def _extract_private_entries(
    obj: Any,
    path: list[str],
    extracted: list[dict[str, Any]],
    private_account: bool = False,
    private_namespaces: set[str] | frozenset[str] = frozenset(),
) -> Any:
    """Recursively strip private keys (e.g. _private_answers) into an isolated list."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            here = [*path, k]
            private_listening_ns = (
                path == ["listening"] and _is_private_namespace(k, v)
            )
            private_scoped_dict = isinstance(v, dict) and _is_private_or_restricted_scope(v)
            sensitive = (
                k in _PRIVATE_FIELD_NAMES or k in _LOCATION_FIELD_NAMES
                or private_listening_ns
                or private_scoped_dict
                or (private_account and k in _PRIVATE_ACCOUNT_KEYS)
                or (k == "note" and path and path[-1] == "covenant")
                or (k == "value" and any(obj.get(key) in _PRIVATE_FIELD_NAMES | _LOCATION_FIELD_NAMES
                    for key in ("key", "namespace") if isinstance(obj.get(key), str)))
            )
            if k == "covenant":
                if isinstance(v, dict):
                    safe = {key: val for key, val in v.items() if key in _COVENANT_SAFE_KEYS or key == "note"}
                    cleaned[k] = _extract_private_entries(
                        safe, here, extracted, private_account, private_namespaces
                    )
                continue
            if sensitive:
                extracted.append({"path": here, "value": deepcopy(v)})
            else:
                cleaned[k] = _extract_private_entries(
                    v, here, extracted, private_account, private_namespaces
                )
        return cleaned
    if isinstance(obj, list):
        if path == ["auditum", "listenings"]:
            out_list: list[Any] = []
            for i, item in enumerate(obj):
                if _is_private_listening_item(item, private_namespaces, private_account):
                    extracted.append({"path": [*path, str(i)], "value": deepcopy(item)})
                    out_list.append({})
                else:
                    out_list.append(
                        _extract_private_entries(
                            item, [*path, str(i)], extracted, private_account, private_namespaces
                        )
                    )
            return out_list
        out_items: list[Any] = []
        for i, item in enumerate(obj):
            if isinstance(item, dict) and _is_private_or_restricted_scope(item):
                extracted.append({"path": [*path, str(i)], "value": deepcopy(item)})
                out_items.append({})
            else:
                out_items.append(
                    _extract_private_entries(
                        item, [*path, str(i)], extracted, private_account, private_namespaces
                    )
                )
        return out_items
    return deepcopy(obj)


def _restore_private_entries(root: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    allowed_leaf_keys = _PRIVATE_FIELD_NAMES | _LOCATION_FIELD_NAMES | _PRIVATE_ACCOUNT_KEYS
    split_value_labels = _PRIVATE_FIELD_NAMES | _LOCATION_FIELD_NAMES
    protected_root_keys = frozenset({
        "akousma_id", "schema_version", "created_at", "provenance", "audio", "lineage", "covenant",
    })
    private_root = (
        _is_private_record_root(root)
        or blocks_untyped_prose(retained_covenant(root))
        or any(
            isinstance(item, dict)
            and isinstance(item.get("path"), list)
            and item["path"][:2] == ["extensions", "akousmata.app"]
            and isinstance(item.get("value"), dict)
            and _is_private_or_restricted_scope(item["value"])
            for item in entries
        )
    )
    for item in entries:
        path = item.get("path")
        val = item.get("value")
        if not isinstance(path, list) or not path or not all(isinstance(k, str) for k in path):
            raise ValueError("Invalid private disclosure path")
        private_listening_path = (
            len(path) == 2
            and path[0] == "listening"
            and isinstance(val, dict)
            and (
                private_root
                or _is_private_namespace(path[1], val)
                or blocks_untyped_prose(retained_covenant({"listening": {path[1]: val}}))
            )
        )
        private_auditum_listening_path = (
            len(path) == 3
            and path[0] == "auditum"
            and path[1] == "listenings"
            and path[2].isdecimal()
            and isinstance(val, dict)
        )
        private_scoped_dict_path = (
            isinstance(val, dict)
            and _is_private_or_restricted_scope(val)
            and path[0] not in protected_root_keys
        )
        is_split_value = path[-1] == "value" and not private_listening_path and not private_scoped_dict_path
        if (
            path[-1] not in allowed_leaf_keys
            and not private_listening_path
            and not private_auditum_listening_path
            and not private_scoped_dict_path
            and not is_split_value
        ):
            raise ValueError("Invalid private disclosure path")
        cur: Any = root
        ok = True
        for seg in path[:-1]:
            if isinstance(cur, dict):
                if seg not in cur:
                    if is_split_value:
                        ok = False
                        break
                    cur[seg] = {}
                cur = cur[seg]
            elif isinstance(cur, list) and seg.isdecimal() and int(seg) < len(cur):
                cur = cur[int(seg)]
            else:
                ok = False
                break
        if is_split_value:
            if not ok or not isinstance(cur, dict) or not any(
                isinstance(cur.get(key), str) and cur[key] in split_value_labels
                for key in ("key", "namespace")
            ):
                raise ValueError("Invalid private disclosure path")
            cur["value"] = deepcopy(val)
            continue
        if ok:
            if isinstance(cur, list):
                if (private_auditum_listening_path or private_scoped_dict_path) and path[-1].isdecimal():
                    idx = int(path[-1])
                    if idx < len(cur) and cur[idx] == {}:
                        cur[idx] = deepcopy(val)
                else:
                    raise ValueError("Invalid private disclosure path")
            elif isinstance(cur, dict):
                if (
                    private_scoped_dict_path
                    and path[-1] not in allowed_leaf_keys
                    and not private_listening_path
                    and path[-1] in cur
                ):
                    raise ValueError("Invalid private disclosure path")
                cur[path[-1]] = deepcopy(val)


def _target_fields(record):
    """Only these fields can change across locator quarantine or consent edits."""
    extensions = record.get("extensions") or {}
    fields = {"extensions_present": "extensions" in record, "app_present": "akousmata.app" in extensions}
    for obj, keys in (
        (record.get("audio") or {}, ("uri",)),
        (record.get("provenance") or {}, ("consent_status", "rights_note")),
        (extensions.get("akousmata.app") or {}, ("consent_set_by",)),
    ):
        for key in keys:
            if key in obj:
                fields[key] = obj[key]
    return fields


def _verify_target(record, digest, fields):
    """Recompute a previous base from a bounded delta. Never trust a detached digest."""
    if not isinstance(fields, dict) or not _SHA256_HEX_RE.fullmatch(digest):
        raise ValueError("Invalid overlay target proof")
    prior = deepcopy(record)
    extensions = prior.setdefault("extensions", {})
    app = extensions.setdefault("akousmata.app", {})
    for obj, keys in (
        (prior.get("audio"), ("uri",)),
        (prior["provenance"], ("consent_status", "rights_note")),
        (app, ("consent_set_by",)),
    ):
        if obj is None:
            continue
        for key in keys:
            if key in fields:
                if not isinstance(fields[key], str):
                    raise ValueError("Invalid overlay target fields")
                obj[key] = fields[key]
            else:
                obj.pop(key, None)
    if not app and not fields.get("app_present"):
        extensions.pop("akousmata.app", None)
    if not extensions and not fields.get("extensions_present"):
        prior.pop("extensions", None)
    if fields != _target_fields(prior) or digest not in (canonical_legacy_sha256(prior), _historical_sha256(prior)):
        raise ValueError("Invalid overlay target proof")


_RANGE_PAIR_KEYS = frozenset({
    "source_time_range_ms", "target_time_range_ms", "time_range_ms", "window_ms", "aperture_hz",
})


def _is_feature(key, value):
    if not isinstance(value, (list, dict)):
        return False
    if key in _RANGE_PAIR_KEYS and _valid_range_pair(value) is not None:
        return False
    if key in _FEATURE_OFFLOAD_KEYS or key.lower() in {
        "mfcc", "chroma", "spectrum", "spectral_features", "feature_vector", "featurevector",
        "similarityvector", "feature_values", "dsp_features", "spectral_bands",
    }:
        return True
    # Producer-specific numeric arrays and matrices also carry raw DSP data.
    return isinstance(value, list) and bool(value) and all(
        type(item) in (int, float) or (isinstance(item, list) and _is_feature("", item))
        for item in value
    )


def _contains_features(value, key=""):
    if _is_feature(key, value):
        return True
    if isinstance(value, dict):
        return any(_contains_features(item, k) for k, item in value.items())
    return isinstance(value, list) and any(_contains_features(item) for item in value)


def _offload_features(record, threshold_bytes):
    """Replace vectors throughout the record before constructing any public layer."""
    references = []
    blobs = {}

    def visit(value, path):
        if not isinstance(value, (dict, list)):
            return deepcopy(value)
        key = path[-1] if path else ""
        # Preserve the size fallback for untyped producer payloads. Never
        # replace a required structural field just because it is large.
        size_candidate = (
            len(path) > 1 and path[0] in ("listening", "annotations", "extensions")
            and (isinstance(value, list) or not any(isinstance(v, (dict, list)) for v in value.values()))
        )
        feature = _is_feature(key, value)
        if feature or size_candidate:
            raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
            if feature or len(raw) >= threshold_bytes:
                digest = hashlib.sha256(raw).hexdigest()
                filename = f"features/sha256/{digest}.json"
                blobs[digest] = (raw, "json", "application/json")
                references.append({
                    "json_path": path, "sha256": digest, "path": filename,
                    "mime": "application/json", "kind": f"akousma.{key}"[:128], "bytes": len(raw),
                })
                return {"$auditum_feature_ref": f"sha256:{digest}", "path": filename}
        if isinstance(value, dict):
            return {k: visit(v, [*path, k]) for k, v in value.items()}
        return [visit(v, [*path, str(i)]) for i, v in enumerate(value)]

    return visit(record, []), references, blobs


def _restore_offloaded_features(
    root: dict[str, Any],
    offloaded_records: list[dict[str, Any]],
    payloads: dict[str, bytes],
) -> None:
    for item in offloaded_records:
        fpath = item.get("path")
        jpath = item.get("json_path")
        match = _FEATURE_PATH_RE.fullmatch(fpath) if isinstance(fpath, str) else None
        if (not match or match[1] != item.get("sha256") or not isinstance(jpath, list)
                or not jpath or not all(isinstance(key, str) for key in jpath)):
            raise ValueError("Invalid offloaded feature path")
        raw = payloads.get(fpath)
        if raw is None:
            continue
        # Open top-level fields have no fixed path allowlist. Require the
        # original, digest-bound placeholder at the exact restoration site.
        cur = root
        for seg in jpath:
            parent = cur
            if isinstance(parent, dict) and seg in parent:
                key = seg
            elif isinstance(parent, list) and seg.isdecimal() and int(seg) < len(parent):
                key = int(seg)
            else:
                raise ValueError("Invalid offloaded feature path")
            cur = parent[key]
        expected = {"$auditum_feature_ref": "sha256:" + match[1], "path": fpath}
        if cur != expected or hashlib.sha256(raw).hexdigest() != match[1]:
            raise ValueError("Offloaded feature binding mismatch")
        parent[key] = json.loads(raw.decode("utf-8"))


def _collect_standard_embeddings(
    record: dict[str, Any],
    *,
    restrict_public: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], dict[tuple[str, str], tuple[bytes, str, str]]]:
    """Emit standardized float32 embedding features scoped to their originating namespace.

    Reads ONLY the sanitized/filtered record (post inline-audio & private-entry stripping,
    pre JSON feature offloading). Deduplicates physical `.f32` blobs independently from
    `feature_ref` descriptors so distinct embedding spaces sharing identical float32 bytes
    retain every descriptor while sharing one physical blob file.
    """
    from .model_ecology import embedding as parse_embedding

    if restrict_public or _is_private_or_restricted_scope(record):
        return {}, [], {}

    by_namespace: dict[str, list[dict[str, Any]]] = {}
    unscoped_refs: list[dict[str, Any]] = []
    blobs: dict[tuple[str, str], tuple[bytes, str, str]] = {}

    def _extract_from_candidates(candidates: list[Any], target_list: list[dict[str, Any]]) -> None:
        seen_ref_digests = {sha256_jcs_hex(r) for r in target_list}
        for cand in candidates:
            if not isinstance(cand, dict) or parse_embedding(cand) is None:
                continue
            space = cand["space"]
            vec = cand["vector"]
            if has_inline_audio_payload(space):
                continue
            try:
                ref, _rel_path, raw = auditum.build_embedding_feature(
                    vec,
                    space,
                    reidentification_risk="medium",
                )
                ref["representation_class"] = "embedding"
                ref["reconstructability"] = "non_invertible_summary"
                auditum.validate_feature_reconstructability(ref)
            except Exception:
                continue
            if has_inline_audio_payload(ref):
                continue
            ref_digest = sha256_jcs_hex(ref)
            if ref_digest in seen_ref_digests:
                continue
            seen_ref_digests.add(ref_digest)
            target_list.append(ref)
            blobs.setdefault((ref["sha256"], "f32"), (raw, "f32", ref["mime"]))

    app_ext = (record.get("extensions") or {}).get("akousmata.app")
    if isinstance(app_ext, dict) and not _is_private_or_restricted_scope(app_ext):
        app_cands: list[Any] = [app_ext.get("embedding"), app_ext.get("embedding_vector")]
        if isinstance(app_ext.get("embeddings"), list):
            app_cands.extend(app_ext["embeddings"])
        _extract_from_candidates(app_cands, unscoped_refs)

    listening = record.get("listening")
    if isinstance(listening, dict):
        for ns in sorted(listening.keys()):
            entry = listening.get(ns)
            if not isinstance(entry, dict) or _is_private_namespace(ns, entry):
                continue
            payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
            if not isinstance(payload, dict) or _is_private_or_restricted_scope(payload):
                continue
            ns_cands: list[Any] = [payload.get("embedding"), payload.get("embedding_vector")]
            if isinstance(payload.get("embeddings"), list):
                ns_cands.extend(payload["embeddings"])
            ns_refs: list[dict[str, Any]] = []
            _extract_from_candidates(ns_cands, ns_refs)
            if ns_refs:
                by_namespace[ns] = ns_refs

    return by_namespace, unscoped_refs, blobs


def _attach_valid_observation_fields(obs_layer: dict[str, Any], updates: dict[str, Any]) -> bool:
    """Attach optional draft2 observation fields only when valid under Core schema & time rules."""
    if not updates or has_inline_audio_payload(updates):
        return False
    from auditum.errors import AUDITUM_E_INVALID_LAYER, AuditumError
    from auditum.graph import check_time
    from auditum.schema import validate as validate_auditum_schema

    trial = {
        "schema": "auditum.layer/1",
        "parent_ids": ["sha256:" + "0" * 64],
        "created_at": "1970-01-01T00:00:00Z",
        **obs_layer,
        **updates,
    }
    try:
        validate_auditum_schema(trial, "layer", AUDITUM_E_INVALID_LAYER)
        check_time(trial, {})
    except (AuditumError, TypeError, ValueError):
        return False
    obs_layer.update(updates)
    return True


def _enrich_observation_metadata(
    obs_layer: dict[str, Any],
    record: dict[str, Any],
    namespace: str | None,
    listening_id_to_layer: dict[str, str],
    *,
    strict_namespace: bool = False,
) -> None:
    """Propagate model-native listening metadata into Core v1.0-draft3 observation fields.

    Reads ONLY the sanitized/filtered record and validates every optional enrichment against
    its exact Core schema contract, gracefully omitting unsupported or malformed optional fields.
    """
    if _is_private_or_restricted_scope(record):
        return
    listening = record.get("listening")
    if isinstance(listening, dict):
        if namespace is not None:
            namespaces = [namespace] if namespace in listening else []
        elif strict_namespace:
            namespaces = []
        else:
            namespaces = sorted(listening.keys())
    else:
        namespaces = []

    payloads: list[dict[str, Any]] = []
    for ns in namespaces:
        entry = listening.get(ns)
        if not isinstance(entry, dict) or _is_private_namespace(ns, entry):
            continue
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
        if isinstance(payload, dict) and not _is_private_or_restricted_scope(payload):
            payloads.append(payload)

    valid_existing_layers = {
        lid for lid in listening_id_to_layer.values()
        if isinstance(lid, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", lid)
    }

    for payload in payloads:
        if "listening_mode" not in obs_layer:
            mode = payload.get("listening_mode") or payload.get("akouo_mode") or payload.get("mode")
            if isinstance(mode, str) and mode.strip():
                _attach_valid_observation_fields(obs_layer, {"listening_mode": mode.strip()[:128]})

        if "mode_frame" not in obs_layer:
            raw_mf = payload.get("mode_frame")
            raw_om = payload.get("orientation_mode")
            mf_out: dict[str, Any] = {}
            if isinstance(raw_mf, dict):
                fam = raw_mf.get("family")
                if isinstance(fam, str) and fam in _VALID_MODE_FAMILIES:
                    mf_out["family"] = fam
                    if isinstance(raw_mf.get("mode_id"), str) and raw_mf["mode_id"].strip():
                        mf_out["mode_id"] = raw_mf["mode_id"].strip()[:128]
                    if isinstance(raw_mf.get("submodes"), list):
                        subs = []
                        for sm in raw_mf["submodes"]:
                            if isinstance(sm, str) and sm.strip():
                                s_clean = sm.strip()[:128]
                                if s_clean not in subs:
                                    subs.append(s_clean)
                        if subs:
                            mf_out["submodes"] = subs
                    role = raw_mf.get("role")
                    if isinstance(role, str) and role in _VALID_MODE_ROLES:
                        mf_out["role"] = role
                    cs = raw_mf.get("causal_situation")
                    if isinstance(cs, str) and cs in _VALID_CAUSAL_SITUATIONS:
                        mf_out["causal_situation"] = cs
                    for opt_str, lim in (("tradition", 256), ("skill_ref", 256)):
                        val = raw_mf.get(opt_str)
                        if isinstance(val, str) and val.strip():
                            mf_out[opt_str] = val.strip()[:lim]
            elif isinstance(raw_om, dict):
                fam = raw_om.get("family")
                if isinstance(fam, str) and fam in _VALID_MODE_FAMILIES:
                    mf_out["family"] = fam
                    if isinstance(raw_om.get("mode_id"), str) and raw_om["mode_id"].strip():
                        mf_out["mode_id"] = raw_om["mode_id"].strip()[:128]
                    role = raw_om.get("role")
                    if isinstance(role, str) and role in _VALID_MODE_ROLES:
                        mf_out["role"] = role
            else:
                mode_candidate = (
                    raw_om
                    if isinstance(raw_om, str) and raw_om.strip()
                    else (payload.get("listening_mode") or payload.get("akouo_mode") or payload.get("mode"))
                )
                if isinstance(mode_candidate, str) and mode_candidate.strip():
                    mode_key = mode_candidate.strip().lower().replace("_", "-")
                    mapped_family = _AKOUO_MODE_TO_FAMILY.get(mode_key)
                    if mapped_family is not None:
                        mf_out = {"family": mapped_family, "mode_id": mode_candidate.strip()[:128]}
            if mf_out:
                _attach_valid_observation_fields(obs_layer, {"mode_frame": mf_out})

        if "orientation_sha256" not in obs_layer:
            lprof = payload.get("listening_profile") if isinstance(payload.get("listening_profile"), dict) else {}
            osha = _clean_sha256(payload.get("orientation_sha256")) or _clean_sha256(lprof.get("document_sha256"))
            if osha:
                _attach_valid_observation_fields(obs_layer, {"orientation_sha256": osha})

        if "reading_convention" not in obs_layer and isinstance(payload.get("reading_convention"), dict):
            rc_in = payload["reading_convention"]
            rc_id = rc_in.get("id")
            rc_rev = rc_in.get("revision")
            if isinstance(rc_id, str) and rc_id.strip() and isinstance(rc_rev, str) and rc_rev.strip():
                _attach_valid_observation_fields(
                    obs_layer,
                    {"reading_convention": {"id": rc_id.strip()[:128], "revision": rc_rev.strip()[:64]}},
                )

        # Map earworm/analysis-evidence/v1 or explicit input_rendition into input_rendition
        if "input_rendition" not in obs_layer:
            raw_rend = payload.get("input_rendition")
            view = payload.get("view") if isinstance(payload.get("view"), dict) else None
            rend: dict[str, Any] = {}
            if isinstance(raw_rend, dict):
                rform = raw_rend.get("representation_form")
                if isinstance(rform, str) and rform in _VALID_REPRESENTATION_FORMS:
                    rend["representation_form"] = rform
                bbasis = raw_rend.get("binding_basis")
                if isinstance(bbasis, str) and bbasis in _VALID_BINDING_BASES:
                    rend["binding_basis"] = bbasis
                enc = raw_rend.get("encoding")
                if isinstance(enc, str) and enc.strip():
                    rend["encoding"] = enc.strip()[:128]
                ssha = _clean_sha256(raw_rend.get("submitted_sha256"))
                if ssha:
                    rend["submitted_sha256"] = ssha
                sr = raw_rend.get("sample_rate_hz")
                if type(sr) is int and 1 <= sr <= 1000000:
                    rend["sample_rate_hz"] = sr
                ch = raw_rend.get("channels")
                if type(ch) is int and 1 <= ch <= 256:
                    rend["channels"] = ch
                ssamp = raw_rend.get("start_sample")
                if type(ssamp) is int and 0 <= ssamp <= _MAX_SAFE_INT:
                    rend["start_sample"] = ssamp
                esamp = raw_rend.get("end_sample")
                if type(esamp) is int and 1 <= esamp <= _MAX_SAFE_INT:
                    rend["end_sample"] = esamp
                for k in ("start_ms", "end_ms"):
                    val = _safe_nonneg_float(raw_rend.get(k))
                    if val is not None:
                        rend[k] = val
                if isinstance(raw_rend.get("transformations"), list):
                    tr = [x.strip()[:256] for x in raw_rend["transformations"] if isinstance(x, str) and x.strip()]
                    if tr:
                        rend["transformations"] = tr
            elif isinstance(view, dict):
                ssha = _clean_sha256(view.get("content_sha256"))
                if ssha:
                    rend["submitted_sha256"] = ssha
                sr = view.get("sample_rate_hz")
                if type(sr) is int and 1 <= sr <= 1000000:
                    rend["sample_rate_hz"] = sr
                ch = view.get("channels")
                if type(ch) is int and 1 <= ch <= 256:
                    rend["channels"] = ch
                s_ms = _safe_nonneg_float(view.get("start_seconds"), scale=1000.0, ndigits=3)
                if s_ms is not None:
                    rend["start_ms"] = s_ms
                e_ms = _safe_nonneg_float(view.get("end_seconds"), scale=1000.0, ndigits=3)
                if e_ms is not None:
                    rend["end_ms"] = e_ms
                if isinstance(view.get("transformations"), list):
                    tr = [x.strip()[:256] for x in view["transformations"] if isinstance(x, str) and x.strip()]
                    if tr:
                        rend["transformations"] = tr
            if rend:
                if "start_sample" in rend and "end_sample" in rend and rend["end_sample"] <= rend["start_sample"]:
                    rend.pop("start_sample", None)
                    rend.pop("end_sample", None)
                if "start_ms" in rend and "end_ms" in rend and rend["end_ms"] < rend["start_ms"]:
                    rend.pop("start_ms", None)
                    rend.pop("end_ms", None)
                if "end_sample" in rend and "start_sample" not in rend:
                    rend.pop("end_sample", None)
                if "end_ms" in rend and "start_ms" not in rend:
                    rend.pop("end_ms", None)
                if rend:
                    _attach_valid_observation_fields(obs_layer, {"input_rendition": rend})

        # Map model apparatus fields when present
        if "apparatus" not in obs_layer:
            app_in = payload.get("apparatus") if isinstance(payload.get("apparatus"), dict) else {}
            app_out: dict[str, Any] = {}
            for src_k, dst_k, limit in (
                ("provider_id", "provider_id", 128),
                ("model_id", "model_id", 256),
                ("requested_model_id", "requested_model_id", 256),
                ("deployment_id", "deployment_id", 128),
                ("revision", "revision", 128),
                ("runtime_backend", "runtime_backend", 64),
                ("name", "name", 256),
                ("version", "version", 128),
            ):
                val = app_in.get(src_k) if src_k in app_in else payload.get(src_k)
                if isinstance(val, str) and val.strip():
                    app_out[dst_k] = val.strip()[:limit]
            for sha_k in ("weights_sha256", "input_sha256", "prompt_sha256"):
                val = _clean_sha256(app_in.get(sha_k) if sha_k in app_in else payload.get(sha_k))
                if val:
                    app_out[sha_k] = val
            raw_ap = app_in.get("aperture_hz") if "aperture_hz" in app_in else payload.get("aperture_hz")
            ap_pair = _valid_range_pair(raw_ap)
            if ap_pair is not None:
                app_out["aperture_hz"] = [ap_pair[0], ap_pair[1]]
            if isinstance(app_in.get("notes"), str) and app_in["notes"].strip():
                app_out["notes"] = app_in["notes"].strip()[:2048]
            if app_out:
                _attach_valid_observation_fields(obs_layer, {"apparatus": app_out})

        # Map context_policy / context_layer_ids (only referencing layers already present)
        if "context_policy" not in obs_layer:
            cpol = payload.get("context_policy")
            if isinstance(cpol, str):
                if cpol == "independent":
                    _attach_valid_observation_fields(obs_layer, {"context_policy": "independent"})
                elif cpol == "informed":
                    raw_ctx = payload.get("context_layer_ids")
                    if not isinstance(raw_ctx, list):
                        raw_ctx = payload.get("context_listening_ids")
                    if isinstance(raw_ctx, list):
                        resolved_ctx: list[str] = []
                        for x in raw_ctx:
                            if not isinstance(x, str):
                                continue
                            resolved = listening_id_to_layer.get(x, x)
                            if resolved in valid_existing_layers and resolved not in resolved_ctx:
                                resolved_ctx.append(resolved)
                        if resolved_ctx:
                            _attach_valid_observation_fields(
                                obs_layer,
                                {"context_policy": "informed", "context_layer_ids": resolved_ctx},
                            )

        # Map claim_permissions when valid and consistent with tier bases
        if "claim_permissions" not in obs_layer and isinstance(payload.get("claim_permissions"), dict):
            cp_in = payload["claim_permissions"]
            cp_out = {
                k: cp_in[k]
                for k in (
                    "heard_allowed",
                    "measured_allowed",
                    "inferred_allowed",
                    "interpreted_allowed",
                    "speculative_allowed",
                )
                if type(cp_in.get(k)) is bool
            }
            if cp_out:
                _attach_valid_observation_fields(obs_layer, {"claim_permissions": cp_out})

        # Map telemetry when valid
        if "telemetry" not in obs_layer and isinstance(payload.get("telemetry"), dict):
            tel_in = payload["telemetry"]
            tel_status = tel_in.get("status")
            if isinstance(tel_status, str) and tel_status in _VALID_TELEMETRY_STATUSES:
                tel_out: dict[str, Any] = {"status": tel_status}
                for nk in ("latency_ms", "cost_usd"):
                    val = _safe_nonneg_float(tel_in.get(nk))
                    if val is not None:
                        tel_out[nk] = val
                for ik in ("input_tokens", "output_tokens"):
                    v = tel_in.get(ik)
                    if type(v) is int and 0 <= v <= _MAX_SAFE_INT:
                        tel_out[ik] = v
                _attach_valid_observation_fields(obs_layer, {"telemetry": tel_out})

    # Fallback to covenant digest ONLY when no explicit orientation digest was supplied.
    if "orientation_sha256" not in obs_layer:
        cov = record.get("covenant") if isinstance(record.get("covenant"), dict) else {}
        cov_sha = _clean_sha256(cov.get("sha256"))
        if cov_sha:
            _attach_valid_observation_fields(obs_layer, {"orientation_sha256": cov_sha})


def _extract_observation_tiers(
    record: dict[str, Any],
    namespace: str | None,
    *,
    strict_namespace: bool = False,
) -> list[dict[str, Any]]:
    listening = record.get("listening")
    if not isinstance(listening, dict):
        return []
    if namespace is not None:
        namespaces = [namespace] if namespace in listening else []
    elif strict_namespace:
        namespaces = []
    else:
        namespaces = sorted(listening.keys())
    tiers: list[dict[str, Any]] = []
    for ns in namespaces:
        entry = listening.get(ns)
        if not isinstance(entry, dict) or _is_private_namespace(ns, entry):
            continue
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
        events: list[dict[str, Any]] = []
        claims = payload.get("listening_claims") if isinstance(payload, dict) else None
        hearing = payload.get("hearing_evidence") or {}
        denied = payload.get("heard") is False or (
            isinstance(hearing, dict) and (hearing.get("confirmed") is False
            or hearing.get("kind") == "hearing_not_attested"))
        if isinstance(claims, dict) and not denied:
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
                        conf = _safe_nonneg_float(claim.get("confidence"))
                        if conf is not None and conf <= 1.0:
                            ev["confidence"] = conf
                        events.append(ev)
                    elif isinstance(claim, str) and claim.strip():
                        events.append({"label": claim.strip()[:1024], "basis": basis})
        if not events and not denied and isinstance(hearing, dict) and hearing.get("confirmed") is True:
            summary = entry.get("summary")
            if isinstance(summary, str) and summary.strip():
                events.append({"label": summary.strip()[:1024], "basis": "observed"})
        tier_obj: dict[str, Any] = {"name": str(ns)[:128], "events": events}
        raw_cat = (
            payload.get("tier_category")
            if isinstance(payload, dict) and "tier_category" in payload
            else (payload.get("category") if isinstance(payload, dict) else None)
        )
        if isinstance(raw_cat, str) and raw_cat in _VALID_TIER_CATEGORIES:
            tier_obj["category"] = raw_cat
        if isinstance(payload, dict):
            submode = payload.get("submode")
            if isinstance(submode, str) and submode.strip():
                tier_obj["submode"] = submode.strip()[:128]
            fref_sha = _clean_sha256(payload.get("feature_ref_sha256"))
            if fref_sha:
                tier_obj["feature_ref_sha256"] = fref_sha
        tiers.append(tier_obj)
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

    sanitized = _extract_private_entries(_walk(payload, []), [], private_entries)
    return (sanitized if isinstance(sanitized, dict) else {}), location_entries, private_entries


def _prepare_overlay_disclosures(
    overlay: dict[str, Any],
    *,
    record_authority: str,
    fallback_created_at: str,
    private_account: bool = False,
    private_namespaces: set[str] | frozenset[str] = frozenset(),
    keep_inline_audio: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract sensitive overlay payload fields into Merkle-isolated owner_local disclosures."""
    cleaned, inline = _split_inline_audio(overlay)
    if not keep_inline_audio:
        overlay = cleaned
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

    overlay_is_private = (
        private_account
        or _is_private_or_restricted_scope(overlay)
        or _overlay_has_private_scope(raw_payload, private_namespaces)
        or (overlay.get("kind") == "relisten" and bool(private_entries))
    )
    if overlay_is_private or inline or _contains_features(raw_payload):
        # The actor, reason, model metadata and free-form edits may each identify
        # the listener or private pass. Isolate the whole body in owner_local.
        body = {"payload": deepcopy(raw_payload), "actor": overlay.get("actor", "local-curator")}
        if "reason" in overlay:
            body["reason"] = overlay["reason"]
        _add_overlay_disc("private_note", "overlay.private_body", "private_body", [body])
        return {}, overlay_disclosures, overlay_bindings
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

    isolated = any(b["target_field"] == "overlay.private_body" for b in overlay_bindings)
    ext_overlay: dict[str, Any] = {
        "overlay_id": overlay["overlay_id"],
        "overlay_kind": kind,
        "original_created_at": overlay["created_at"],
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
        "actor": {"type": "human", "id": "local-curator" if isolated else str(overlay.get("actor") or "operator")},
        "ext": {
            AUDITUM_AKOUSMA_PROFILE_ID: ext_overlay,
        },
    }
    if kind == "summary_rename" and isinstance(sanitized_payload.get("summary"), str):
        layer["title"] = sanitized_payload["summary"][:512]
    if not isolated and isinstance(overlay.get("reason"), str) and overlay["reason"].strip():
        layer["note"] = overlay["reason"].strip()[:8192]
    if kind == "relation":
        _validate_relation_ranges_in_payload(overlay.get("payload"))
        _validate_relation_ranges_in_payload(sanitized_payload)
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
            if isinstance(rel.get("target_genesis_id"), str) and re.fullmatch(r"sha256:[0-9a-f]{64}", rel["target_genesis_id"]):
                item["target_genesis_id"] = rel["target_genesis_id"]
            if isinstance(rel.get("target_layer_id"), str) and re.fullmatch(r"sha256:[0-9a-f]{64}", rel["target_layer_id"]):
                item["target_layer_id"] = rel["target_layer_id"]
            for rng_key in ("source_time_range_ms", "target_time_range_ms"):
                if rng_key in rel:
                    pair = _valid_range_pair(rel[rng_key])
                    if pair is None:
                        raise ValueError(
                            f"Invalid {rng_key}: expected finite [start_ms, end_ms] with 0 <= start <= end"
                        )
                    item[rng_key] = [pair[0], pair[1]]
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
    export_context: dict[str, Any] | None = None,
    approved_features: list[str] | None = None,
    local_only: bool = True,
    authority: str | None = None,
    overlays: list[dict[str, Any]] | None = None,
    include_markdown: bool = True,
    overwrite: bool = False,
    signing_private_key: bytes | None = None,
    signer_label: str | None = None,
    policies: list[Any] | None = None,
) -> Path | bytes:
    """Convert an akousma record (v1.0-v1.9) into a verified auditum/1 archive or .auditum.d/ bundle.

    Returns packed `.auditum` bytes when `output_path` is None, or `Path(output_path)` otherwise.
    """
    if not isinstance(record, dict) or not record.get("akousma_id"):
        raise ValueError("akousma_to_auditum: record must be a dict carrying akousma_id")
    if target_projection not in ("full", "thin", "redacted", "absent"):
        raise ValueError(f"akousma_to_auditum: invalid target_projection {target_projection!r}")

    original = record
    legacy_sha256 = canonical_legacy_sha256(original)
    private_entries: list[dict[str, Any]] = []
    app = (record.get("extensions") or {}).get("akousmata.app") or {}
    human = (app.get("human_record") or {}) if isinstance(app, dict) else {}
    manual = bool(human) or "human.note" in (record.get("listening") or {})
    private_account = manual and (
        any(obj.get(key) in ("private", "owner_local") for obj in (human, app, record)
            if isinstance(obj, dict) for key in ("privacy", "visibility"))
        or blocks_untyped_prose(retained_covenant(record))
    )
    if approved_features is not None:
        if "approved_feature" in (export_context or {}):
            raise ValueError("Supply a single feature approval list")
        if not isinstance(approved_features, list) or not all(
            isinstance(d, str) and _SHA256_HEX_RE.fullmatch(d) for d in approved_features
        ):
            raise ValueError("Feature approvals require exact SHA-256 digests")
        export_context = {**(export_context or {}), "approved_feature": approved_features}
    nonlocal_export = target_projection != "full" or not local_only or export_context is not None or bool(strip_audiences)
    destination = (export_context or {}).get("destination_audience", media_release_audience)
    if media_release_audience and destination != media_release_audience:
        raise ValueError("Media release audience differs from export destination")
    if has_inline_audio_payload([
        destination, authority, media_release_authority, media_release_basis, signer_label,
        external_resolvers, strip_audiences,
    ]):
        raise ValueError("Export metadata must not carry inline audio")
    if store is not None and store.forgotten(record["akousma_id"]):
        raise ValueError("Cannot export a forgotten akousma")
    lineage_relations = (original.get("lineage") or {}).get("relations")
    if lineage_relations is not None:
        _validate_relation_ranges_in_payload(lineage_relations)
    orig_listening = record.get("listening") if isinstance(record.get("listening"), dict) else {}
    private_namespaces = {
        ns for ns, entry in orig_listening.items()
        if _is_private_namespace(ns, entry)
    }
    restrict_public_enrichment = (
        private_account
        or _is_private_or_restricted_scope(record)
        or _is_private_or_restricted_scope(app)
        or _is_private_or_restricted_scope(human)
    )
    record, inline_audio = _split_inline_audio(record)
    location = record.pop("location", None)
    record = _extract_private_entries(
        record,
        [],
        private_entries,
        private_account=restrict_public_enrichment,
        private_namespaces=private_namespaces,
    )
    sanitized_record = record
    # Scan before deriving the profile, observation tiers or public metadata.
    offloaded_records = []
    feature_blobs = {}
    if offload_features or nonlocal_export:
        record, offloaded_records, feature_blobs = _offload_features(record, feature_offload_threshold_bytes)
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

    if isinstance(location, dict):
        _add_disclosure("owner_local", "location", "location", {"location": location})
    clean_listening = record.get("listening") or {}
    clean_annotations = record.get("annotations") or {}
    clean_extensions = record.get("extensions") or {}
    extra_top = {k: v for k, v in record.items() if k not in _KNOWN_RECORD_KEYS}

    if private_entries:
        _add_disclosure(
            "owner_local",
            "private_note",
            "private_entries",
            {"private_entries": private_entries},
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
        for key in ("type", "content_hash", "duration_seconds", "sample_rate", "channels", "provenance_id", "media"):
            if key in audio and audio[key] is not None:
                audio_meta[key] = deepcopy(audio[key])
        if isinstance(audio.get("uri"), str) and audio["uri"]:
            _add_disclosure("owner_local", "other", "audio.uri", {"audio_uri": audio["uri"]})

        resolved_bytes: bytes | None = None
        if include_audio and media_status not in {"ephemeral_local", "withheld", "absent"} and target_projection != "absent" and store is not None and isinstance(audio.get("uri"), str) and audio["uri"].startswith("akousmata://objects/"):
            resolved_path = store.resolve_uri(audio["uri"], content_hash=audio.get("content_hash"))
            if resolved_path is not None and resolved_path.is_file():
                resolved_bytes = read_archive_bytes(resolved_path)[0]

        declared_sha = _clean_sha256(audio.get("content_hash"))
        if resolved_bytes is not None:
            actual_sha = hashlib.sha256(resolved_bytes).hexdigest()
        else:
            actual_sha = declared_sha

        duration_ms = _safe_nonneg_float(audio.get("duration_seconds"), scale=1000.0)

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

        if store is not None and actual_sha and effective_status in {"embedded", "external"}:
            if store.media_revoked(record["akousma_id"], actual_sha, audience=destination, for_export=True):
                raise ValueError("Media release revoked for this export destination")
            if not store.canonical_media_allowed(record["akousma_id"], actual_sha, audience=destination):
                raise ValueError("No current host-approved media release for this audience")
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
            if nonlocal_export and not external_resolvers:
                raise ValueError("Thin export requires approved external resolvers")
            if external_resolvers is not None and (not isinstance(external_resolvers, list) or
                    not all(isinstance(v, str) and v and v == v.strip() for v in external_resolvers)):
                raise ValueError("Invalid external resolvers")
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
            sr_val = _safe_nonneg_float(audio.get("sample_rate"))
            if sr_val is not None and sr_val > 0.0:
                ext_entry["sample_rate_hz"] = sr_val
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

    keep_inline_audio = bool(
        embedded_media_sha and include_audio and not nonlocal_export and destination in (None, "owner_local")
        and prov.get("consent_status") not in ("restricted", "denied", "revoked")
    )
    if inline_audio and keep_inline_audio:
        _add_disclosure("owner_local", "other", "audio.inline", {"entries": inline_audio})

    target_bindings = []
    if overlays and store is not None:
        targets = {ov["target_record_sha256"] for ov in overlays}
        history = store.overlay_target_history(original, targets)
        target_bindings = store.overlay_target_bindings(original, overlays, history)
        if history and (keep_inline_audio or not has_inline_audio_payload(history)):
            _add_disclosure("owner_local", "other", "overlay.target_history", {"overlay_targets": history})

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
    for key in ("listening", "tags", "annotations", "extensions"):
        if key not in record:
            profile_payload.pop(key, None)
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
    if target_bindings:
        profile_payload["overlay_target_bindings"] = target_bindings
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
    if not restrict_public_enrichment and isinstance(prov.get("device"), str) and prov["device"]:
        cap_dict["device"] = prov["device"][:256]
    cap_sr = _safe_nonneg_float(audio.get("sample_rate")) if audio else None
    if cap_sr is not None and cap_sr > 0.0:
        cap_dict["sample_rate_hz"] = cap_sr
    if audio and isinstance(audio.get("channels"), int) and not isinstance(audio["channels"], bool) and audio["channels"] >= 1:
        cap_dict["channels"] = audio["channels"]
    if not restrict_public_enrichment and isinstance(prov.get("capture_conditions"), str) and prov["capture_conditions"]:
        cap_dict["notes"] = prov["capture_conditions"][:2048]
    if cap_dict:
        capture_apparatus = cap_dict

    profiles = [AUDITUM_CORE_PROFILE_ID, AUDITUM_GOVERNANCE_PROFILE_ID, AUDITUM_AKOUSMA_PROFILE_ID]
    logical_ids = [f"{_AKOUSMA_URN_PREFIX}{record['akousma_id']}"]

    # Pre-sort overlays in causal topological order and isolate any sensitive overlay fields
    from . import _topo_sort_overlays

    ordered_overlays = _topo_sort_overlays(list(overlays)) if overlays else []
    for ov in ordered_overlays:
        if ov.get("kind") == "relation":
            _validate_relation_ranges_in_payload(ov.get("payload"))
    prepared_overlays = [
        (
            ov,
            _prepare_overlay_disclosures(
                ov,
                record_authority=record_authority,
                fallback_created_at=created_at,
                private_account=restrict_public_enrichment,
                private_namespaces=private_namespaces,
                keep_inline_audio=keep_inline_audio,
            ),
        )
        for ov in ordered_overlays
    ]
    initial_projection = "thin" if target_projection == "thin" else "full"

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
                "digest": _historical_sha256(original),
                "canonicalization": HISTORICAL_CANONICALIZATION,
            },
            {
                "alg": "sha256",
                "digest": legacy_sha256,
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
                    emb_dur = _safe_nonneg_float(audio.get("duration_seconds"), scale=1000.0)
                    if emb_dur is not None:
                        m_item["duration_ms"] = emb_dur
                    emb_sr = _safe_nonneg_float(audio.get("sample_rate"))
                    if emb_sr is not None and emb_sr > 0.0:
                        m_item["sample_rate_hz"] = emb_sr
                    if isinstance(audio.get("channels"), int) and not isinstance(audio["channels"], bool) and audio["channels"] >= 1:
                        m_item["channels"] = audio["channels"]

        manifest["genesis_id"] = genesis_id
        manifest["head_ids"] = [genesis_id]
        # Only the new genesis and its optional signature and human-readable
        # preview change. Preserve metadata of all other objects verbatim.
        from auditum.container import role_for_path, media_type_for_path, default_compression_for_path
        manifest["entries"].pop(gen_path.relative_to(work_dir).as_posix())
        changed = [new_gen_path]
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
            changed.append(spath)
        if include_markdown:
            md = work_dir / "AUDITUM.md"
            md.write_text(auditum.render_auditum_md(
                manifest, {genesis_id: gen_obj},
                present_disclosure_ids={x["disclosure_id"] for x in disclosure_bindings},
                signature_count=int(signing_private_key is not None)), encoding="utf-8")
            changed.append(md)
        for path in changed:
            rel = path.relative_to(work_dir).as_posix()
            blob = path.read_bytes()
            manifest["entries"][rel] = {
                "bytes": len(blob), "sha256": hashlib.sha256(blob).hexdigest(),
                "role": role_for_path(rel), "media_type": media_type_for_path(rel),
                "compression": "stored" if default_compression_for_path(rel) == 0 else "deflate",
            }
        (work_dir / MANIFEST_NAME).write_bytes(canonicalize_bytes(manifest))
        auditum.verify(work_dir).raise_if_invalid()

        # 6. Append Core observation layer(s) (carrying feature_refs for any offloaded DSP blobs)
        aud_block = record.get("auditum") if isinstance(record.get("auditum"), dict) else {}
        listenings = aud_block.get("listenings") if isinstance(aud_block.get("listenings"), list) else []
        valid_listenings = [
            item for item in listenings
            if isinstance(item, dict)
            and item
            and not _is_private_listening_item(item, private_namespaces, restrict_public_enrichment)
        ]
        listening_id_to_layer: dict[str, str] = {}

        json_refs_by_ns: dict[str, list[dict[str, Any]]] = {}
        unscoped_json_refs: list[dict[str, Any]] = []
        for item in offloaded_records:
            fref = {
                "sha256": item["sha256"],
                "mime": item["mime"],
                "kind": item["kind"],
                "path": item["path"],
            }
            jpath = item.get("json_path") or []
            if len(jpath) >= 2 and jpath[0] == "listening" and isinstance(jpath[1], str):
                json_refs_by_ns.setdefault(jpath[1], []).append(fref)
            else:
                unscoped_json_refs.append(fref)

        all_feature_blobs: dict[tuple[str, str], tuple[bytes, str, str]] = {
            (sha, blob_ext): (blob_bytes, blob_ext, blob_mime)
            for sha, (blob_bytes, blob_ext, blob_mime) in feature_blobs.items()
        }
        std_refs_by_ns: dict[str, list[dict[str, Any]]] = {}
        unscoped_std_refs: list[dict[str, Any]] = []
        if offload_features and not restrict_public_enrichment:
            std_refs_by_ns, unscoped_std_refs, std_emb_blobs = _collect_standard_embeddings(
                sanitized_record,
                restrict_public=restrict_public_enrichment,
            )
            for bkey, bval in std_emb_blobs.items():
                all_feature_blobs.setdefault(bkey, bval)

        written_blob_keys: set[tuple[str, str]] = set()

        def _dedupe_refs(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            seen: set[str] = set()
            for r in refs:
                d = sha256_jcs_hex(r)
                if d not in seen:
                    seen.add(d)
                    out.append(r)
            return out

        def _blobs_for_refs(refs: list[dict[str, Any]]) -> list[tuple[bytes, str, str]] | None:
            pending: list[tuple[bytes, str, str]] = []
            for r in refs:
                fpath = r.get("path") or ""
                fext = fpath.rsplit(".", 1)[-1] if "." in fpath else (
                    "f32" if r.get("dtype") == "float32" else "json"
                )
                bkey = (r["sha256"], fext)
                if bkey not in written_blob_keys and bkey in all_feature_blobs:
                    pending.append(all_feature_blobs[bkey])
                    written_blob_keys.add(bkey)
            return pending or None

        def _append_observation(
            obs_layer: dict[str, Any],
            refs: list[dict[str, Any]],
            *,
            obs_created_at: str,
        ) -> str:
            nonlocal manifest
            clean_refs = _dedupe_refs(refs)
            if clean_refs:
                obs_layer["feature_refs"] = clean_refs
            if (not include_audio or nonlocal_export) and has_inline_audio_payload(obs_layer):
                raise ValueError("Public observation layer must not carry inline audio")
            obs_id, manifest = auditum.append_layer(
                work_dir,
                obs_layer,
                parent_ids=[genesis_id],
                created_at=obs_created_at,
                features=_blobs_for_refs(clean_refs),
                signing_private_key=signing_private_key,
                signer_label=signer_label,
                signature_purpose="authorship" if signing_private_key else None,
                include_markdown=include_markdown,
            )
            return obs_id

        if valid_listenings:
            plural = len(valid_listenings) > 1
            for item in valid_listenings:
                ltype = _LISTENER_TYPE_MAP.get(str(item.get("listener_type") or "other"), "model")
                raw_ns = item.get("report_namespace")
                ns = raw_ns if isinstance(raw_ns, str) and raw_ns else None
                strict_ns = plural or ns is not None or ltype == "human"
                obs_layer: dict[str, Any] = {
                    "kind": "observation",
                    "listener": {
                        "type": ltype,
                        "id": str(item.get("listener_id") or "unknown")[:512],
                    },
                    "time_basis": "unanchored",
                    "tiers": _extract_observation_tiers(record, ns, strict_namespace=strict_ns),
                }
                if not restrict_public_enrichment:
                    _enrich_observation_metadata(
                        obs_layer,
                        sanitized_record,
                        ns,
                        listening_id_to_layer,
                        strict_namespace=strict_ns,
                    )
                if media_entries or media_files:
                    obs_layer["media_ref"] = "m0"
                if isinstance(item.get("note"), str) and item["note"].strip():
                    obs_layer["summary"] = item["note"].strip()[:8192]

                layer_refs: list[dict[str, Any]] = []
                if ns is not None:
                    layer_refs.extend(json_refs_by_ns.pop(ns, []))
                    layer_refs.extend(std_refs_by_ns.pop(ns, []))
                elif not strict_ns:
                    for rem_ns in sorted(set(json_refs_by_ns) | set(std_refs_by_ns)):
                        layer_refs.extend(json_refs_by_ns.pop(rem_ns, []))
                        layer_refs.extend(std_refs_by_ns.pop(rem_ns, []))
                    layer_refs.extend(unscoped_json_refs)
                    layer_refs.extend(unscoped_std_refs)
                    unscoped_json_refs.clear()
                    unscoped_std_refs.clear()

                obs_id = _append_observation(
                    obs_layer,
                    layer_refs,
                    obs_created_at=_normalize_rfc3339(item.get("created_at") or created_at),
                )
                if isinstance(item.get("listening_id"), str):
                    listening_id_to_layer[item["listening_id"]] = obs_id

            # Emit dedicated model observation layers for any unclaimed listening namespaces
            # that carry embeddings or offloaded DSP features, keeping them off human layers.
            for rem_ns in sorted(set(json_refs_by_ns) | set(std_refs_by_ns)):
                rem_refs = json_refs_by_ns.pop(rem_ns, []) + std_refs_by_ns.pop(rem_ns, [])
                if not rem_refs:
                    continue
                rem_layer: dict[str, Any] = {
                    "kind": "observation",
                    "listener": {"type": "model", "id": rem_ns[:512]},
                    "time_basis": "unanchored",
                    "tiers": _extract_observation_tiers(record, rem_ns, strict_namespace=True),
                }
                if not restrict_public_enrichment:
                    _enrich_observation_metadata(
                        rem_layer,
                        sanitized_record,
                        rem_ns,
                        listening_id_to_layer,
                        strict_namespace=True,
                    )
                if media_entries or media_files:
                    rem_layer["media_ref"] = "m0"
                _append_observation(rem_layer, rem_refs, obs_created_at=created_at)

            if unscoped_json_refs or unscoped_std_refs:
                unscoped_layer: dict[str, Any] = {
                    "kind": "observation",
                    "listener": {"type": "model", "id": originating_app[:512]},
                    "time_basis": "unanchored",
                    "tiers": [],
                }
                if media_entries or media_files:
                    unscoped_layer["media_ref"] = "m0"
                _append_observation(
                    unscoped_layer,
                    unscoped_json_refs + unscoped_std_refs,
                    obs_created_at=created_at,
                )
        else:
            def _legacy_listener_for_namespace(ns: str, entry: Any, *, total_ns: int) -> dict[str, str]:
                if ns == "human" or ns.startswith("human."):
                    return {"type": "human", "id": ns[:512]}
                if ns == "sensor" or ns.startswith("sensor."):
                    return {"type": "sensor", "id": ns[:512]}
                if isinstance(entry, dict):
                    ltype_raw = entry.get("listener_type")
                    if not isinstance(ltype_raw, str) and isinstance(entry.get("payload"), dict):
                        ltype_raw = entry["payload"].get("listener_type")
                    if isinstance(ltype_raw, str) and ltype_raw in _LISTENER_TYPE_MAP:
                        return {"type": _LISTENER_TYPE_MAP[ltype_raw], "id": ns[:512]}
                lid = originating_app if (total_ns == 1 and originating_app != "akousmata") else ns
                return {"type": "model", "id": lid[:512]}

            all_legacy_ns = sorted(
                ns for ns in (
                    set(clean_listening.keys())
                    | set(json_refs_by_ns.keys())
                    | set(std_refs_by_ns.keys())
                )
                if ns not in private_namespaces and not _is_private_namespace(ns, clean_listening.get(ns))
            )
            legacy_listeners = {
                ns: _legacy_listener_for_namespace(ns, clean_listening.get(ns), total_ns=len(all_legacy_ns))
                for ns in all_legacy_ns
            }
            attach_unscoped_to_ns = None
            if len(all_legacy_ns) == 1:
                only_ns = all_legacy_ns[0]
                if (
                    legacy_listeners[only_ns]["type"] == "model"
                    and only_ns == originating_app
                    and not json_refs_by_ns.get(only_ns)
                    and not std_refs_by_ns.get(only_ns)
                ):
                    ns_entry = clean_listening.get(only_ns)
                    ns_payload = (
                        ns_entry.get("payload")
                        if isinstance(ns_entry, dict) and isinstance(ns_entry.get("payload"), dict)
                        else (ns_entry if isinstance(ns_entry, dict) else {})
                    )
                    ns_apparatus = ns_payload.get("apparatus") if isinstance(ns_payload.get("apparatus"), dict) else {}
                    ns_model = ns_apparatus.get("model_id") or ns_payload.get("model_id")
                    contradicts_model = (
                        isinstance(ns_model, str)
                        and bool(ns_model.strip())
                        and any(
                            isinstance((ref.get("embedding_space") or {}).get("model"), str)
                            and ref["embedding_space"]["model"].strip().lower() != ns_model.strip().lower()
                            for ref in unscoped_std_refs
                        )
                    )
                    if not contradicts_model:
                        attach_unscoped_to_ns = only_ns

            for ns in all_legacy_ns:
                listener = legacy_listeners[ns]
                ns_refs = json_refs_by_ns.pop(ns, []) + std_refs_by_ns.pop(ns, [])
                if ns == attach_unscoped_to_ns:
                    ns_refs.extend(unscoped_json_refs)
                    ns_refs.extend(unscoped_std_refs)
                    unscoped_json_refs.clear()
                    unscoped_std_refs.clear()
                if restrict_public_enrichment and not ns_refs:
                    continue
                obs_layer = {
                    "kind": "observation",
                    "listener": listener,
                    "time_basis": "unanchored",
                    "tiers": _extract_observation_tiers(record, ns, strict_namespace=True),
                }
                if not restrict_public_enrichment:
                    _enrich_observation_metadata(
                        obs_layer,
                        sanitized_record,
                        ns,
                        listening_id_to_layer,
                        strict_namespace=True,
                    )
                if media_entries or media_files:
                    obs_layer["media_ref"] = "m0"
                ns_entry = clean_listening.get(ns)
                ns_summary = ns_entry.get("summary") if isinstance(ns_entry, dict) else None
                if isinstance(ns_summary, str) and ns_summary.strip():
                    obs_layer["summary"] = ns_summary.strip()[:8192]
                elif len(all_legacy_ns) == 1 and isinstance(record.get("summary"), str) and record["summary"].strip():
                    obs_layer["summary"] = record["summary"].strip()[:8192]
                _append_observation(obs_layer, ns_refs, obs_created_at=created_at)

            if unscoped_json_refs or unscoped_std_refs:
                unscoped_layer = {
                    "kind": "observation",
                    "listener": {"type": "model", "id": originating_app[:512]},
                    "time_basis": "unanchored",
                    "tiers": [],
                }
                if media_entries or media_files:
                    unscoped_layer["media_ref"] = "m0"
                if not all_legacy_ns and isinstance(record.get("summary"), str) and record["summary"].strip():
                    unscoped_layer["summary"] = record["summary"].strip()[:8192]
                _append_observation(
                    unscoped_layer,
                    unscoped_json_refs + unscoped_std_refs,
                    obs_created_at=created_at,
                )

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

        # Recheck after deriving the actual genesis. A freshly authored DAG
        # cannot stand in for an already revoked encounter.
        if store is not None:
            if store.forgotten(genesis_id):
                raise ValueError("Cannot export a forgotten Auditum encounter")
            for media in manifest["media"]:
                if media["status"] in ("embedded", "external") and store.media_revoked(
                    record["akousma_id"], media["sha256"], genesis_id=genesis_id,
                    audience=destination, for_export=True,
                ):
                    raise ValueError("Media release revoked for this export destination")

        # Optional decoupled media_release layer (required if non-local projection keeps embedded audio)
        release_id = None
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
            release_id, manifest = auditum.append_layer(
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

        if nonlocal_export:
            # Only authoring inputs supplied by the local host can approve
            # freshly minted releases. Never authorize an imported declaration.
            if policies is not None and "policies" in (export_context or {}):
                raise ValueError("Supply a single policies list")
            context = {
                "destination_audience": media_release_audience or "public",
                "evaluation_time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "public_fields_reviewed": True,
                "reviewed_profiles": [AUDITUM_AKOUSMA_PROFILE_ID],
                "approved_receipts": [release_id] if release_id and media_release_audience else [],
                "approved_external": [sha256_jcs_hex(m) for m in manifest["media"]
                                      if m["status"] == "external" and external_resolvers],
                **(export_context or {}),
            }
            if policies is not None:
                context["policies"] = list(policies)
            effective_policies = context.get("policies")
            projected = Path(tmp_str) / "projected.auditum.d"
            auditum.project(
                work_dir, projected, target_projection=target_projection, authority=gov_authority,
                strip_audiences=sorted({"owner_local", *(strip_audiences or [])}),
                strip_unreleased_media=True,
                policies=effective_policies,
                context=context, created_at=created_at, signing_private_key=signing_private_key,
                signer_label=signer_label, include_markdown=include_markdown,
            )
            work_dir = projected
            auditum.authorize_export(work_dir, context, policies=effective_policies)

        # 11. Verify fail-closed before emitting bytes or writing output
        verify_policies = (export_context or {}).get("policies") if policies is None else policies
        report = auditum.verify(
            work_dir,
            verify_signatures=bool(signing_private_key),
            policies=verify_policies,
        )
        report.raise_if_invalid()
        if not include_audio:
            final_container = load_container(work_dir, limits=ARCHIVE_LIMITS)
            final_layers, _ = _extract_layers_and_disclosures(final_container)
            if has_inline_audio_payload(final_layers):
                raise ValueError("Finalized public layers must not carry inline audio when include_audio=False")

        if output_path is None:
            packed_tmp = Path(tmp_str) / "out.auditum"
            auditum.pack(work_dir, packed_tmp, overwrite=True, verify_signatures=bool(signing_private_key))
            return read_archive_bytes(packed_tmp)[0]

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


MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
ARCHIVE_LIMITS = auditum.ContainerLimits(max_media_bytes=MAX_ARCHIVE_BYTES, max_metadata_bytes=MAX_ARCHIVE_BYTES)


def read_archive_bytes(source: Path | str | bytes) -> tuple[bytes, str]:
    """Bound the packed input before parsing, hashing the same bytes that will be verified."""
    digest = hashlib.sha256()
    if isinstance(source, bytes):
        if len(source) > MAX_ARCHIVE_BYTES:
            raise ValueError("Auditum archive exceeds 64 MiB limit")
        return source, hashlib.sha256(source).hexdigest()
    chunks = []
    size = 0
    with Path(source).open("rb") as fp:
        while chunk := fp.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_ARCHIVE_BYTES:
                raise ValueError("Auditum archive exceeds 64 MiB limit")
            digest.update(chunk)
            chunks.append(chunk)
    return b"".join(chunks), digest.hexdigest()


def _open_container_any(
    source,
    *,
    verify_signatures=False,
    registry=None,
    approved_pruning=(),
    packed=None,
    policies=None,
):
    """Read exactly one bounded container and verify the in-memory snapshot."""
    try:
        if not isinstance(source, bytes) and Path(source).is_dir():
            digest = None
            container = load_container(source, limits=ARCHIVE_LIMITS)
        else:
            raw, digest = packed if packed is not None else read_archive_bytes(source)
            with tempfile.TemporaryDirectory(prefix="akousma-auditum-read-") as root:
                path = Path(root) / "input.auditum"
                path.write_bytes(raw)
                container = load_container(path, limits=ARCHIVE_LIMITS)
        report = auditum.verify_container(
            container, verify_signatures=verify_signatures, registry=registry,
            approved_pruning=approved_pruning, policies=policies, limits=ARCHIVE_LIMITS,
        )
        report.raise_if_invalid()
    except auditum.AuditumError as exc:
        raise ValueError(f"Invalid Auditum archive: {exc}") from exc
    return report, container, digest


def auditum_public_evidence(source, *, verify_signatures=False, policies=None) -> dict[str, Any]:
    """Verified structural evidence only. Excludes arbitrary prose, payloads and identities."""
    report, container, digest = _open_container_any(
        source, verify_signatures=verify_signatures, policies=policies
    )
    layers, _ = _extract_layers_and_disclosures(container)
    pol = getattr(report, "policy_conformance", None) or {}
    return {
        "genesis_id": container.manifest["genesis_id"], "archive_sha256": digest,
        "projection": container.manifest["projection"], "pruning": report.pruning,
        "head_ids": sorted(container.manifest["head_ids"]),
        "layers": [{"layer_id": lid, "kind": layer["kind"], "parent_ids": layer["parent_ids"]}
                   for lid, layer in sorted(layers.items())],
        "media_statuses": [entry["status"] for entry in container.manifest["media"]],
        "policy_conformance": {
            "status": str(pol.get("status") or "none"),
            "policy_count": int(pol.get("policy_count") or 0),
            "violation_count": len(pol.get("violations") or ()),
            "unverified_external_count": len(pol.get("unverified_external_policies") or ()),
        },
    }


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
        private_body = None
        for binding in ov_ext.get("disclosure_bindings") or []:
            if not isinstance(binding, dict):
                continue
            did = binding.get("disclosure_id")
            disc = disclosures.get(did)
            if disc is None:
                continue
            dpayload = disc.get("payload") or {}
            if dpayload.get("overlay_id") != ov_ext["overlay_id"] or did not in layer.get("disclosures", []):
                raise ValueError("Invalid overlay disclosure binding")
            if binding.get("target_field") == "overlay.private_body":
                [private_body] = dpayload["private_body"]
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
            "created_at": str(ov_ext.get("original_created_at") or layer.get("created_at") or "1970-01-01T00:00:00Z"),
            "actor": str(actor_obj.get("id") or "operator"),
            "payload": payload,
        }
        if isinstance(layer.get("note"), str) and layer["note"]:
            ov_out["reason"] = layer["note"]
        if private_body is not None:
            if not isinstance(private_body, dict) or set(private_body) - {"payload", "actor", "reason"}:
                raise ValueError("Invalid private overlay")
            ov_out.update(private_body)
        extracted.append(ov_out)
    return _topo_sort_overlays(extracted)


def auditum_extract_overlays(
    source: Path | str | bytes,
    *,
    verify_signatures: bool = False,
    registry: dict[str, Any] | None = None,
    policies: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Verify an Auditum Record and return its akousma overlays, rehydrating any present disclosures."""
    _report, container, _archive_sha = _open_container_any(
        source,
        verify_signatures=verify_signatures,
        registry=registry,
        policies=policies,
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
    policies: list[Any] | None = None,
) -> dict[str, Any]:
    """Verify an Auditum Record and reconstruct its canonical akousma dict losslessly.

    Raises ValueError if verification fails or if the archive does not carry
    ``ext["org.sonicfieldlabs.akousma/1"]``.
    """
    _report, container, _archive_sha = _open_container_any(
        source,
        verify_signatures=verify_signatures,
        registry=registry,
        policies=policies,
    )
    record = _decode_akousma(container, verify_legacy_digest=verify_legacy_digest, apply_overlays=apply_overlays)
    # Exact archival reconstruction is for digest comparison only. A normal
    # decode never imports a producer-local path as a recipient locator.
    if not verify_legacy_digest and isinstance(record.get("audio"), dict):
        record["audio"].pop("uri", None)
    return record


def _decode_akousma(container, *, verify_legacy_digest=False, apply_overlays=False):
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
            if k in _KNOWN_RECORD_KEYS:
                raise ValueError("Reserved key in extra_top_level")
            record[k] = deepcopy(v)

    # Restore export-safe audio_meta
    audio_meta = profile.get("audio_meta")
    if isinstance(audio_meta, dict):
        audio_out: dict[str, Any] = {"asset_id": audio_meta["asset_id"]}
        for key in ("type", "content_hash", "duration_seconds", "sample_rate", "channels", "provenance_id", "media"):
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

    # Restore after all private parents have been reconstructed. Inline
    # sound can never replace a public field or serve as a local locator.
    for binding in profile.get("disclosure_bindings") or []:
        did = binding["disclosure_id"]
        if binding["target_field"] == "audio.inline" and did in disclosures:
            disc = disclosures[did]
            if disc["audience"] != "owner_local" or did not in genesis_layer.get("disclosures", []):
                raise ValueError("Invalid inline audio disclosure")
            _restore_inline_audio(record, disc["payload"]["entries"])

    if record["akousma_id"] != profile["akousma_id"] or record["schema_version"] != profile["schema_version"]:
        raise ValueError("Disclosures cannot redefine the canonical identity")

    if verify_legacy_digest:
        recomputed = canonical_legacy_sha256(record)
        recomputed_hist = _historical_sha256(record)
        jcs_digests = {
            item.get("digest")
            for item in ((genesis_layer or {}).get("legacy_digests") or [])
            if isinstance(item, dict) and item.get("canonicalization") == "rfc8785-jcs"
        }
        historical = {
            item.get("digest")
            for item in ((genesis_layer or {}).get("legacy_digests") or [])
            if isinstance(item, dict) and item.get("canonicalization") == HISTORICAL_CANONICALIZATION
        }
        if "legacy_source_sha256" in profile:
            if profile["legacy_source_sha256"] not in (recomputed, recomputed_hist):
                # RFC 8785 JCS normalizes IEEE-754 integer-valued floats (e.g. 8.0 -> 8);
                # accept when genesis legacy_digests confirms exact RFC 8785 JCS equivalence.
                if sha256_jcs_hex(record) not in jcs_digests or profile["legacy_source_sha256"] not in historical:
                    raise ValueError(
                        f"Legacy digest mismatch after reconstruction: {recomputed} != {profile['legacy_source_sha256']}"
                    )
        elif jcs_digests or historical:
            if recomputed not in jcs_digests and recomputed_hist not in historical:
                raise ValueError("Legacy digest mismatch against genesis legacy_digests")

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
    policies: list[Any] | None = None,
) -> dict[str, Any]:
    """Verify and summarize any Auditum Record (Tier 0 external OR SFL-profiled) for store indexing."""
    report, container, archive_sha256 = _open_container_any(
        source,
        verify_signatures=verify_signatures,
        registry=registry,
        policies=policies,
    )
    return _summary(report, container, archive_sha256)


def _policy_summary(report):
    pol = getattr(report, "policy_conformance", None) or {}
    return {
        "policy_status": str(pol.get("status") or "none"),
        "policy_violations": [
            {k: v[k] for k in ("code", "policy_id", "rule", "layer_id") if k in v}
            for v in (pol.get("violations") or ())
            if isinstance(v, dict)
        ],
    }


def _summary(report, container, archive_sha256):
    manifest = container.manifest
    layers, disclosures = _extract_layers_and_disclosures(container)
    genesis_id = manifest["genesis_id"]
    genesis_layer = layers.get(genesis_id)

    akousma_id: str | None = None
    is_sfl_akousma = False
    if isinstance(genesis_layer, dict):
        sfl_ext = (genesis_layer.get("ext") or {}).get(AUDITUM_AKOUSMA_PROFILE_ID)
        if (
            isinstance(sfl_ext, dict)
            and not validate_auditum_akousma_profile(sfl_ext)
            and isinstance(sfl_ext.get("akousma_id"), str)
            and sfl_ext["akousma_id"].strip()
        ):
            akousma_id = sfl_ext["akousma_id"]
            is_sfl_akousma = True

    listener_kinds_set: set[str] = set()
    has_disputes = False
    has_absences = any(
        isinstance(m, dict) and (m.get("status") in ("absent", "withheld", "ephemeral_local") or "absence_kind" in m)
        for m in (manifest.get("media") or [])
    )
    forgetting_tombstones: list[dict[str, Any]] = []
    source_genesis_ids: set[str] = set()
    mode_frames: list[dict[str, Any]] = []
    tier_categories: set[str] = set()
    reconstructability_states: set[str] = set()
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
            if isinstance(layer.get("mode_frame"), dict):
                mode_frames.append(deepcopy(layer["mode_frame"]))
            for tier in layer.get("tiers") or []:
                if isinstance(tier, dict) and isinstance(tier.get("category"), str):
                    tier_categories.add(tier["category"])
            for fref in layer.get("feature_refs") or []:
                if isinstance(fref, dict):
                    reconstructability_states.add(auditum.effective_reconstructability(fref))
        elif kind == "derivation":
            for sgid in layer.get("source_genesis_ids") or []:
                if isinstance(sgid, str) and _SHA256_REF_RE.fullmatch(sgid):
                    source_genesis_ids.add(sgid)
        elif kind == "dispute":
            has_disputes = True
        elif kind == "governance":
            if layer.get("subtype") in ("refusal", "route_decision") or layer.get("withheld") or layer.get("absences"):
                has_absences = True
        elif kind == "forgetting":
            has_absences = True
            forgetting_tombstones.append({
                "layer_id": lid,
                "pruned_layer_ids": list(layer.get("pruned_layer_ids") or []),
                "pruned_media_sha256": list(layer.get("pruned_media_sha256") or []),
                "pruned_disclosure_ids": list(layer.get("pruned_disclosure_ids") or []),
                "pruned_feature_sha256": list(layer.get("pruned_feature_sha256") or []),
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
        **_policy_summary(report),
        "source_genesis_ids": sorted(source_genesis_ids),
        "mode_frames": mode_frames,
        "tier_categories": sorted(tier_categories),
        "reconstructability_states": sorted(reconstructability_states),
    }


__all__ = [
    "AUDITUM_AKOUSMA_PROFILE_ID",
    "AUDITUM_CORE_PROFILE_ID",
    "AUDITUM_GOVERNANCE_PROFILE_ID",
    "LEGACY_CANONICALIZATION",
    "HISTORICAL_CANONICALIZATION",
    "FEATURE_OFFLOAD_THRESHOLD_BYTES",
    "canonical_legacy_sha256",
    "has_inline_audio_payload",
    "is_inline_audio_entry",
    "load_auditum_akousma_profile_schema",
    "validate_auditum_akousma_profile",
    "akousma_to_auditum",
    "auditum_extract_overlays",
    "auditum_to_akousma",
    "auditum_summary_for_index",
    "auditum_public_evidence",
    "read_archive_bytes",
]
