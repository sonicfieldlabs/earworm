/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

import { createHash } from "node:crypto";

export const AUDITUM_AKOUSMA_PROFILE_ID = "org.sonicfieldlabs.akousma/1";
export const AUDITUM_CORE_PROFILE_ID = "auditum.core/1";
export const AUDITUM_GOVERNANCE_PROFILE_ID = "auditum.governance/1";

const PRIVATE_KEYS = new Set([
  "_private_answers",
  "private_answers",
  "private_note",
  "private_notes",
  "_private",
  "_private_notes"
]);

const COVENANT_SAFE_KEYS = new Set([
  "id",
  "name",
  "version",
  "contract",
  "sha256",
  "extends",
  "rules_applied",
  "withheld",
  "commitments",
  "note"
]);

const KNOWN_RECORD_KEYS = new Set([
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
  "location"
]);

const ALLOWED_SCHEMA_VERSIONS = new Set([
  "1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0",
  "1.5.0", "1.6.0", "1.7.0", "1.8.0", "1.9.0"
]);

const LISTENER_TYPE_MAP: Record<string, "human" | "model" | "sensor" | "ensemble"> = {
  human: "human",
  sensor: "sensor",
  ensemble: "ensemble",
  agent: "model",
  hybrid: "ensemble",
  community: "ensemble",
  institution: "ensemble",
  habitat: "sensor",
  other_animal: "human",
  other: "model"
};

const DISAGREEMENT_STATUS_MAP: Record<string, "open" | "resolved" | "undetermined"> = {
  preserved: "open",
  resolved: "resolved",
  undetermined: "undetermined"
};

export interface AuditumDisclosureDraft {
  schema: "auditum.disclosure/1";
  audience: string;
  category: "location" | "identity" | "private_note" | "policy_prose" | "ungranted_summary" | "other";
  created_at: string;
  payload: Record<string, unknown>;
  redaction_hint: {
    absence_kind: "refused" | "not_retained" | "unavailable" | "forgotten" | "non_audio";
    subject: string;
    attributed_to: string;
  };
}

export interface AuditumAkousmaProfile {
  profile: "org.sonicfieldlabs.akousma/1";
  akousma_id: string;
  schema_version: string;
  created_at?: string;
  session_id?: string;
  record_kind?: string;
  subject?: string;
  summary?: string;
  audio_meta?: Record<string, unknown>;
  provenance: Record<string, unknown>;
  capture?: Record<string, unknown>;
  covenant?: Record<string, unknown>;
  listening?: Record<string, unknown>;
  auditum?: Record<string, unknown>;
  lineage: Record<string, unknown>;
  tags?: string[];
  annotations?: Record<string, unknown>;
  extensions?: Record<string, unknown>;
  legacy_source_sha256?: string;
  disclosure_bindings?: Array<{
    disclosure_id: string;
    category: string;
    audience: string;
    target_field: string;
  }>;
  extra_top_level?: Record<string, unknown>;
}

export interface AuditumProfileBuildResult {
  profile: AuditumAkousmaProfile;
  disclosures: AuditumDisclosureDraft[];
  logical_ids: string[];
  profiles: string[];
  legacy_source_sha256: string;
}

export interface AuditumLayerBundle {
  profiles: string[];
  logical_ids: string[];
  disclosures: AuditumDisclosureDraft[];
  layers: Array<Record<string, unknown>>;
  profile: AuditumAkousmaProfile;
  legacy_source_sha256: string;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function isFiniteJson(value: unknown): boolean {
  if (typeof value === "number") return Number.isFinite(value);
  if (Array.isArray(value)) return value.every(isFiniteJson);
  if (isPlainObject(value)) return Object.values(value).every(isFiniteJson);
  return true;
}

function canonicalSortJson(value: unknown): string {
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalSortJson).join(",")}]`;
  const keys = Object.keys(value as Record<string, unknown>).sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalSortJson((value as Record<string, unknown>)[k])}`).join(",")}}`;
}

function sha256Hex(text: string): string {
  return createHash("sha256").update(text, "utf8").digest("hex");
}

function normalizeRfc3339(value: unknown): string {
  if (
    typeof value === "string" &&
    /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$/.test(value)
  ) {
    return value;
  }
  return "1970-01-01T00:00:00Z";
}

function stripPrivateEntries(
  value: unknown,
  path: string[],
  out: Array<{ path: string[]; value: unknown }>
): unknown {
  if (Array.isArray(value)) {
    return value.map((item, idx) => stripPrivateEntries(item, [...path, String(idx)], out));
  }
  if (!isPlainObject(value)) return value;
  const cleaned: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(value)) {
    if (PRIVATE_KEYS.has(k)) {
      out.push({ path: [...path, k], value: structuredClone(v) });
    } else {
      cleaned[k] = stripPrivateEntries(v, [...path, k], out);
    }
  }
  return cleaned;
}

function sanitizeCovenant(raw: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = { content_included: false };
  for (const key of COVENANT_SAFE_KEYS) {
    if (!(key in raw)) continue;
    const value = raw[key];
    if (key === "withheld" && Array.isArray(value)) {
      out.withheld = value
        .filter(isPlainObject)
        .map((item) => {
          const entry: Record<string, unknown> = {};
          if (typeof item.rule === "string") entry.rule = item.rule;
          if (typeof item.subject === "string") entry.subject = item.subject;
          if (typeof item.count === "number" && Number.isInteger(item.count) && item.count >= 0) {
            entry.count = item.count;
          }
          return entry;
        });
    } else if (key === "sha256" && typeof value === "string") {
      const hex = value.replace(/^sha256:/, "").trim().toLowerCase();
      if (/^[0-9a-f]{64}$/.test(hex)) out.sha256 = hex;
    } else {
      out[key] = structuredClone(value);
    }
  }
  if (typeof out.id !== "string" || !out.id.trim()) {
    out.id = "unspecified-covenant";
  }
  return out;
}

export function validateAuditumAkousmaProfile(value: unknown): string[] {
  if (!isPlainObject(value)) return ["<root>: profile must be an object"];
  if (!isFiniteJson(value)) return ["<root>: profile must contain finite JSON numbers"];
  const errors: string[] = [];
  if (value.profile !== AUDITUM_AKOUSMA_PROFILE_ID) {
    errors.push(`profile: expected ${AUDITUM_AKOUSMA_PROFILE_ID}`);
  }
  if (typeof value.akousma_id !== "string" || !value.akousma_id.trim()) {
    errors.push("akousma_id: required non-empty string");
  }
  if (typeof value.schema_version !== "string" || !ALLOWED_SCHEMA_VERSIONS.has(value.schema_version)) {
    errors.push("schema_version: unsupported schema version");
  }
  if (!isPlainObject(value.provenance)) {
    errors.push("provenance: required object");
  } else {
    for (const k of ["source_type", "origin", "originating_app"]) {
      if (typeof value.provenance[k] !== "string" || !String(value.provenance[k]).trim()) {
        errors.push(`provenance.${k}: required non-empty string`);
      }
    }
  }
  if (!isPlainObject(value.lineage) || !Array.isArray(value.lineage.parent_akousma_ids)) {
    errors.push("lineage.parent_akousma_ids: required array");
  }
  if ("covenant" in value) {
    if (!isPlainObject(value.covenant)) {
      errors.push("covenant: must be an object");
    } else {
      if (value.covenant.content_included !== false) {
        errors.push("covenant.content_included: must be false (raw covenant prose prohibited)");
      }
      if (typeof value.covenant.id !== "string" || !value.covenant.id.trim()) {
        errors.push("covenant.id: required non-empty string");
      }
      for (const k of Object.keys(value.covenant)) {
        if (k !== "content_included" && !COVENANT_SAFE_KEYS.has(k)) {
          errors.push(`covenant.${k}: unexpected property (prose not permitted)`);
        }
      }
    }
  }
  if ("legacy_source_sha256" in value) {
    if (typeof value.legacy_source_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(value.legacy_source_sha256)) {
      errors.push("legacy_source_sha256: must be 64 lowercase hex characters");
    }
  }
  return errors;
}

export function buildAuditumAkousmaProfile(
  record: Record<string, unknown>,
  options: { authority?: string } = {}
): AuditumProfileBuildResult {
  if (!isPlainObject(record) || typeof record.akousma_id !== "string" || !record.akousma_id.trim()) {
    throw new Error("buildAuditumAkousmaProfile: record must be an object with akousma_id");
  }
  const legacySha = sha256Hex(canonicalSortJson(record));
  const createdAt = normalizeRfc3339(record.created_at);
  const prov = isPlainObject(record.provenance) ? record.provenance : {};
  const rawCov = isPlainObject(record.covenant) ? record.covenant : null;
  const authority = String(
    options.authority ??
      (rawCov && typeof rawCov.id === "string" && rawCov.id ? rawCov.id : undefined) ??
      (typeof prov.originating_app === "string" && prov.originating_app ? prov.originating_app : "earworm")
  );

  const disclosures: AuditumDisclosureDraft[] = [];
  const disclosureBindings: Array<{
    disclosure_id: string;
    category: string;
    audience: string;
    target_field: string;
  }> = [];

  const addDisclosure = (
    audience: string,
    category: AuditumDisclosureDraft["category"],
    targetField: string,
    payload: Record<string, unknown>
  ): void => {
    const disc: AuditumDisclosureDraft = {
      schema: "auditum.disclosure/1",
      audience,
      category,
      created_at: createdAt,
      payload,
      redaction_hint: {
        absence_kind: category === "other" ? "unavailable" : "refused",
        subject: targetField,
        attributed_to: authority
      }
    };
    const digest = sha256Hex(canonicalSortJson(disc));
    disclosures.push(disc);
    disclosureBindings.push({
      disclosure_id: `sha256:${digest}`,
      category,
      audience,
      target_field: targetField
    });
  };

  if (isPlainObject(record.location)) {
    addDisclosure("owner_local", "location", "location", { location: structuredClone(record.location) });
  }

  const privateEntries: Array<{ path: string[]; value: unknown }> = [];
  const cleanListening = stripPrivateEntries(record.listening ?? {}, ["listening"], privateEntries) as Record<string, unknown>;
  const cleanAnnotations = stripPrivateEntries(record.annotations ?? {}, ["annotations"], privateEntries) as Record<string, unknown>;
  const cleanExtensions = stripPrivateEntries(record.extensions ?? {}, ["extensions"], privateEntries) as Record<string, unknown>;
  const extraTop: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(record)) {
    if (!KNOWN_RECORD_KEYS.has(k)) {
      if (PRIVATE_KEYS.has(k)) {
        privateEntries.push({ path: [k], value: structuredClone(v) });
      } else {
        extraTop[k] = stripPrivateEntries(v, [k], privateEntries);
      }
    }
  }
  if (privateEntries.length > 0) {
    addDisclosure("owner_local", "private_note", "private_entries", { private_entries: privateEntries });
  }

  let audioMeta: Record<string, unknown> | undefined;
  if (isPlainObject(record.audio) && typeof record.audio.asset_id === "string") {
    const uri = typeof record.audio.uri === "string" ? record.audio.uri : undefined;
    const extMatch = uri?.toLowerCase().match(/\.([a-z0-9]{1,16})$/);
    audioMeta = {
      asset_id: record.audio.asset_id,
      media_ref_id: "m0",
      ext: extMatch ? extMatch[1] : "wav"
    };
    for (const k of ["type", "content_hash", "duration_seconds", "sample_rate", "channels", "provenance_id"]) {
      if (record.audio[k] !== undefined && record.audio[k] !== null) {
        audioMeta[k] = structuredClone(record.audio[k]);
      }
    }
    if (uri) {
      addDisclosure("owner_local", "other", "audio.uri", { audio_uri: uri });
    }
  }

  const profile: AuditumAkousmaProfile = {
    profile: AUDITUM_AKOUSMA_PROFILE_ID,
    akousma_id: record.akousma_id,
    schema_version: typeof record.schema_version === "string" ? record.schema_version : "1.6.0",
    created_at: typeof record.created_at === "string" ? record.created_at : createdAt,
    provenance: structuredClone(prov),
    lineage: structuredClone(isPlainObject(record.lineage) ? record.lineage : { parent_akousma_ids: [] }),
    listening: cleanListening,
    tags: Array.isArray(record.tags) ? record.tags.map(String) : [],
    annotations: cleanAnnotations,
    extensions: cleanExtensions,
    legacy_source_sha256: legacySha
  };
  if (typeof record.session_id === "string" && record.session_id) profile.session_id = record.session_id;
  if (typeof record.record_kind === "string" && record.record_kind) profile.record_kind = record.record_kind;
  if (typeof record.subject === "string" && record.subject) profile.subject = record.subject;
  if (typeof record.summary === "string") profile.summary = record.summary;
  if (audioMeta) profile.audio_meta = audioMeta;
  if (isPlainObject(record.capture)) profile.capture = structuredClone(record.capture);
  if (rawCov) profile.covenant = sanitizeCovenant(rawCov);
  if (isPlainObject(record.auditum)) profile.auditum = structuredClone(record.auditum);
  if (disclosureBindings.length > 0) profile.disclosure_bindings = disclosureBindings;
  if (Object.keys(extraTop).length > 0) profile.extra_top_level = extraTop;

  const errs = validateAuditumAkousmaProfile(profile);
  if (errs.length > 0) {
    throw new Error(`Invalid org.sonicfieldlabs.akousma/1 profile: ${errs.join("; ")}`);
  }

  return {
    profile,
    disclosures,
    logical_ids: [`urn:sfl:akousma:${record.akousma_id}`],
    profiles: [AUDITUM_CORE_PROFILE_ID, AUDITUM_GOVERNANCE_PROFILE_ID, AUDITUM_AKOUSMA_PROFILE_ID],
    legacy_source_sha256: legacySha
  };
}

export function akousmaToAuditumLayers(
  record: Record<string, unknown>,
  options: { authority?: string } = {}
): AuditumLayerBundle {
  const built = buildAuditumAkousmaProfile(record, options);
  const createdAt = normalizeRfc3339(record.created_at);
  const prov = isPlainObject(record.provenance) ? record.provenance : {};
  const originatingApp = typeof prov.originating_app === "string" && prov.originating_app ? prov.originating_app : "earworm";
  const subject = String(
    (typeof record.subject === "string" && record.subject) ||
      (typeof record.summary === "string" && record.summary) ||
      `Akousma encounter ${record.akousma_id}`
  ).slice(0, 2048);

  const encounter: Record<string, unknown> = {
    schema: "auditum.layer/1",
    kind: "encounter",
    parent_ids: [],
    created_at: createdAt,
    occurred_at: normalizeRfc3339(prov.created_at ?? createdAt),
    subject,
    legacy_digests: [{
      alg: "sha256",
      digest: built.legacy_source_sha256,
      canonicalization: "python-json-sort-keys"
    }],
    ext: {
      [AUDITUM_AKOUSMA_PROFILE_ID]: built.profile
    }
  };
  if (built.profile.disclosure_bindings?.length) {
    encounter.disclosures = built.profile.disclosure_bindings.map((b) => b.disclosure_id).sort();
  }
  const genesisId = `sha256:${sha256Hex(canonicalSortJson(encounter))}`;
  const layers: Array<Record<string, unknown>> = [encounter];

  const aud = isPlainObject(record.auditum) ? record.auditum : null;
  const listeningToLayer = new Map<string, string>();
  const listenings = aud && Array.isArray(aud.listenings) ? aud.listenings : [];
  let headIds = [genesisId];

  for (const item of listenings) {
    if (!isPlainObject(item)) continue;
    const obs: Record<string, unknown> = {
      schema: "auditum.layer/1",
      kind: "observation",
      parent_ids: [genesisId],
      created_at: normalizeRfc3339(item.created_at ?? createdAt),
      listener: {
        type: LISTENER_TYPE_MAP[String(item.listener_type ?? "other")] ?? "model",
        id: String(item.listener_id ?? "unknown")
      },
      time_basis: "unanchored",
      tiers: []
    };
    const obsId = `sha256:${sha256Hex(canonicalSortJson(obs))}`;
    layers.push(obs);
    if (typeof item.listening_id === "string") {
      listeningToLayer.set(item.listening_id, obsId);
    }
    headIds = [...headIds.filter((h) => h !== genesisId), obsId];
  }

  const disagreements = aud && Array.isArray(aud.disagreements) ? aud.disagreements : [];
  for (const dis of disagreements) {
    if (!isPlainObject(dis)) continue;
    const targets = (Array.isArray(dis.listening_ids) ? dis.listening_ids : [])
      .map((id) => listeningToLayer.get(String(id)))
      .filter((id): id is string => Boolean(id));
    const resolvedTargets = targets.length > 0 ? [...new Set(targets)].sort() : [genesisId];
    const status = DISAGREEMENT_STATUS_MAP[String(dis.status ?? "preserved")] ?? "open";
    const dispute: Record<string, unknown> = {
      schema: "auditum.layer/1",
      kind: "dispute",
      parent_ids: resolvedTargets,
      created_at: createdAt,
      target_layer_ids: resolvedTargets,
      status,
      actor: { type: "ensemble", id: originatingApp },
      subject: String(dis.subject ?? "listening disagreement"),
      note: String(dis.subject ?? "preserved disagreement")
    };
    if (status === "resolved") {
      dispute.resolution_note = typeof dis.resolution_note === "string" && dis.resolution_note.trim()
        ? dis.resolution_note
        : "resolved";
    }
    const disId = `sha256:${sha256Hex(canonicalSortJson(dispute))}`;
    layers.push(dispute);
    headIds = [...headIds.filter((h) => !resolvedTargets.includes(h)), disId];
  }

  if (built.profile.covenant) {
    const cov = built.profile.covenant;
    const covSha = typeof cov.sha256 === "string" && /^[0-9a-f]{64}$/.test(cov.sha256)
      ? cov.sha256
      : sha256Hex(canonicalSortJson(cov));
    const policyLayer: Record<string, unknown> = {
      schema: "auditum.layer/1",
      kind: "governance",
      subtype: "policy_ref",
      parent_ids: [...new Set(headIds)].sort(),
      created_at: createdAt,
      authority: String(cov.id),
      policy_id: String(cov.id),
      policy_sha256: covSha,
      content_included: false
    };
    if (Array.isArray(cov.rules_applied) && cov.rules_applied.length > 0) {
      policyLayer.rules_applied = cov.rules_applied.map(String);
    }
    const polId = `sha256:${sha256Hex(canonicalSortJson(policyLayer))}`;
    layers.push(policyLayer);
    headIds = [polId];
  }

  return {
    profiles: built.profiles,
    logical_ids: built.logical_ids,
    disclosures: built.disclosures,
    layers,
    profile: built.profile,
    legacy_source_sha256: built.legacy_source_sha256
  };
}
