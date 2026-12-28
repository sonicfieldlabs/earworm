# The akousmata store

The **akousmata** is the shared, cross-app memory layer — one store that oída, germ, and
algophony all read and write, so a sound listened by oída can be transformed in germ and
evaluated in algophony while carrying one continuous lineage.

## Location

- Default: the platform application-data directory
  (`~/Library/Application Support/akousmata` on macOS,
  `${XDG_DATA_HOME:-~/.local/share}/akousmata` on Linux, or
  `%LOCALAPPDATA%\akousmata` on Windows).
- Override: set `AKOUSMATA_PATH` when every stack component should share a
  different store location.

The data is personal listening memory and is never pushed. Open-research
publication is **export-only** and sanitized (see the spec's consent rule).

## Layout

```
akousmata/
├── index.sqlite            # queryable index of all akousma records (see schema below)
├── objects/                # content-addressed audio + blobs
│   └── <ab>/<sha256>.<ext> # sharded by first 2 hex chars of the content hash
└── README.md
```

Audio referenced by an akousma's `audio.uri` uses `akousmata://objects/<sha256>.<ext>`, resolved
against `objects/`. Records are stored whole (as JSON) in `index.sqlite` for portability; the DB is
an index/cache that can be rebuilt from the JSON blobs.

Python 0.8.3 accepts only a lowercase 64-character SHA-256 and a 1–16-character
lowercase ASCII alphanumeric extension in a sharded object URI. Resolution
verifies existing object bytes and refuses symlinks below the operator-selected
store root, including symlinks back into that store. `resolve_uri(uri,
content_hash=...)` also binds the record's SHA-256 identity when supplied; both
the existing bare digest and `sha256:...` forms are accepted.
Malformed, redirected or corrupted objects resolve to `None`; valid absent
objects still resolve to their expected path. `put_audio` validates the extension
and never overwrites an existing object. External `file://` references remain a
separate host policy and are not resolved by this API.

Audio forgetting uses the same resolver and requires the matching declared hash.
An unsafe or unavailable object is left untouched while metadata forgetting still
writes its durable receipt (`audio_deleted: false`). Any other record sharing
the hash or exact locator preserves the object. This Path-returning API does not
provide process isolation against a concurrent same-user filesystem replacement
between resolution and a host's subsequent file operation.

## `index.sqlite` schema

```sql
CREATE TABLE akousmata (
  akousma_id      TEXT PRIMARY KEY,
  created_at      TEXT NOT NULL,
  originating_app TEXT,            -- oida | germ | algophony
  source_type     TEXT,           -- generated | recorded | imported | ...
  origin          TEXT,           -- live-input | system-output | file | generated
  content_hash    TEXT,
  session_id      TEXT,
  lat             REAL,           -- v0.3: hoisted from record["location"] (nullable)
  lon             REAL,           -- v0.3: hoisted from record["location"] (nullable)
  covenant_id     TEXT,           -- v0.4
  auditum_contract TEXT,          -- v0.5
  listening_count INTEGER NOT NULL DEFAULT 0,
  disagreement_count INTEGER NOT NULL DEFAULT 0,
  honest_absence_count INTEGER NOT NULL DEFAULT 0,
  route_decision_count INTEGER NOT NULL DEFAULT 0, -- v0.6
  stop_decision_count INTEGER NOT NULL DEFAULT 0,  -- v0.6
  record_class    TEXT NOT NULL DEFAULT 'legacy', -- v0.7: derived navigation facet
  revision_of     TEXT,            -- v0.7: auditum.revision.revises_akousma_id
  record          TEXT NOT NULL   -- the full akousma JSON
);
CREATE TABLE listener_type_index ( -- v0.7: lossless attributable types
  akousma_id TEXT NOT NULL,
  listener_type TEXT NOT NULL,
  PRIMARY KEY (akousma_id, listener_type)
);
CREATE TABLE forgetting_receipts (
  receipt_id TEXT PRIMARY KEY,
  akousma_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  actor TEXT NOT NULL,
  reason TEXT NOT NULL,
  receipt TEXT NOT NULL            -- content-free earworm/forgetting-receipt/v1 JSON
);
CREATE TABLE lineage_edges (
  child_id  TEXT NOT NULL,        -- akousma_id
  parent_id TEXT NOT NULL,        -- akousma_id
  PRIMARY KEY (child_id, parent_id)
);
CREATE INDEX idx_lineage_parent ON lineage_edges(parent_id);
CREATE TABLE relation_edges (    -- v0.2: typed kinship links (lineage.relations)
  from_id  TEXT NOT NULL,        -- akousma_id
  rel_type TEXT NOT NULL,        -- variant_of | response_to | same_source_as | recurrence_of | series_with | compares_with | replaces | other
  to_id    TEXT NOT NULL,        -- akousma_id
  PRIMARY KEY (from_id, rel_type, to_id)
);
CREATE INDEX idx_relation_to ON relation_edges(to_id);
CREATE INDEX idx_akousmata_hash ON akousmata(content_hash);
CREATE INDEX idx_akousmata_created ON akousmata(created_at);   -- v0.3
CREATE INDEX idx_akousmata_location ON akousmata(lat, lon);    -- v0.3
```

`lineage_edges` is denormalized from each record's `lineage.parent_akousma_ids` so the lineage
explorer (germ) and batch queries (algophony) can walk ancestry/descendants without scanning.
`relation_edges` (v0.2) is denormalized from `lineage.relations` so kinship — variants, responses,
recurrences, series — is walkable in both directions without confusing it with causal parenthood.

### Store maintenance (v0.2)

- `reindex()` rebuilds both edge tables from the stored records (run once after upgrading a
  pre-relations store).
- `verify()` returns an integrity report — dangling parents, relation targets,
  revision targets, missing audio objects, and invalid records — reported
  rather than dropped: absence is information.
- Richer queries: `query(tag=…, text=…, since=…, until=…, session_id=…, content_hash=…)` and
  `find_by_hash()` for dedupe/recurrence lookups.
- v0.2.1 library operations for navigators: `tags()` (distinct tags with
  counts), `changed_since(iso)` (watchers/realtime feeds), and
  `forget(id, delete_audio=False)` — the backward-compatible boolean memory
  operation; it delegates to `forget_with_receipt(...)`.

### The covenant surface (v0.4, spec v1.3)

- Records' `covenant.id` is hoisted into an indexed `covenant_id` column on
  `put()` (in-place migration, like lat/lon); `query(covenant_id=…)` makes
  "everything listened under this covenant" one indexed call, and
  `reindex()` re-hoists. The block itself carries the covenant's identity
  and honest absence — what was withheld, counted and attributed, never
  described — so filtering and auditing by ethics never exposes withheld
  content.

### The accountable-auditum surface (v0.5, spec v1.4)

- `auditum.contract`, listening count, disagreement count, and honest-absence
  count are hoisted into indexed columns while the canonical JSON block stays
  intact.
- `query(has_auditum=…)` separates current accountable records from legacy
  records; `query(has_disagreement=…)` finds plural hearings whose differences
  need inspection. `reindex()` reconstructs these indexes in place.
- Indexing never collapses the underlying listenings. Each listener, route,
  position, authority decision, receipt, absence, and revision remains in the
  record that supplied it.

### Decision-first memory and forgetting receipts (v0.6, spec v1.5)

- `earworm/auditum/v2` requires at least one addressable route decision. An
  input or capture stop may persist with a category-level `subject` and no
  audio asset or listening pass.
- Route-decision and stop-decision counts are indexed. Use
  `query(has_route_decision=…)` and `query(has_stop_decision=…)` without
  scanning record JSON.
- `forget_with_receipt(id, delete_audio=False, actor=…, reason=…)` removes the
  record and returns a durable `earworm/forgetting-receipt/v1` object.
  `forgotten(id)` and `forgetting_receipts(id)` expose receipts without
  restoring the forgotten record.
- Receipts deliberately exclude content-bearing fields: no summary, tags,
  location, subject, audio URI, hash, or original record. `put()` refuses to
  silently reuse an identifier that has a forgetting receipt.
- Unshared local audio is deleted only when requested; shared content-addressed
  audio remains for other records and the receipt says so. Inbound lineage
  remains dangling and therefore auditable.

### Human and agent listening facets (v0.7, spec v1.6)

- A completed listening may omit `audio` only when it has a non-empty
  `subject`, at least one attributable `auditum.listenings[]` entry, and a
  `raw audio` honest absence with kind `unavailable` or `not_retained`.
  Decision-only records remain distinct and contain no listening pass.
- `listener_type_index` preserves every canonical listener type. Use
  `query(listener_type=…)`; do not infer identity from a producer namespace.
- `record_class` is a coarse indexed navigator facet. `human`, `agent`, and
  `hybrid` describe only the human/agent/hybrid triad. Any attributable type
  outside that triad is `plural_other`, while its exact type remains available
  through `listener_types(record)` and `listener_type_index`.
- `revision_of` supports `query(revision_of=…)`, `revision_chain()`,
  `revision_heads()`, and `current_head()`. A divergent revision component has
  multiple heads; `current_head()` rejects that ambiguity rather than choosing
  one silently.
- Opening a pre-v0.7 store adds and reindexes these derived structures in
  place. The stored JSON string is not rewritten. `reindex()` rebuilds them
  after direct database maintenance.
- Protected listening, auditum, provenance-account, and causal-lineage fields
  remain immutable for every record class. A human-facing edit is a fresh
  record with `auditum.revision`, not an in-place rewrite.

### The location surface (v0.3, spec v1.2)

- Records' `location.lat` / `location.lon` are hoisted into indexed `lat`/`lon`
  columns on `put()`; existing stores migrate in place on open (`ALTER TABLE`,
  nullable, no data rewrite). `reindex()` re-hoists after bulk edits.
- `locations()` returns every located record newest-first — the listening
  map's feed. `near(lat, lon, radius_km=…)` answers "what did I hear around
  here": bounding-box prefilter on the indexed columns, exact haversine
  distance in Python, nearest first. `query(has_location=…)` filters either way.
- Performance housekeeping shipped with it: `created_at` is now indexed
  (every list/timeline/cursor query sorts on it), and `tags()` uses SQLite's
  JSON1 `json_each` instead of parsing every record blob in Python, with the
  old scan kept as a fallback for JSON1-less builds.

### Append-only record overlays and `.auditum` index (v0.12.0, `[source]` `[unit-tested]`)

- `record_overlays` stores immutable content-addressed overlays
  (`overlay_id = sha256(JCS(overlay))`) targeting an existing `akousma_id` and
  its canonical `target_record_sha256` across six kinds: `summary_rename`,
  `evaluation`, `relation`, `annotation`, `lineage_attestation`, and `relisten`.
- `append_overlay()` never mutates the underlying `akousmata.record` row or its
  SHA-256 digest; `get()` always returns the original stored record, while
  `effective_record()` folds `list_overlays()` non-destructively.
- `auditum_records` indexes both SFL-profiled (`org.sonicfieldlabs.akousma/1`)
  and plain external Tier 0 `.auditum` archives (`put_auditum`, `get_auditum`,
  `read_auditum_bytes`, `list_auditums`, `export_record_as_auditum`,
  `forget_auditum`), checking `forgetting_receipts()` and stored forgetting
  tombstones before import so forgotten records are never resurrected.

## Access

All three apps use the reference implementation rather than talking to SQLite directly:

- Python: [`earworm/packages/py-akousma`](../packages/py-akousma) — `AkousmataStore` (put/get/query,
  lineage walks, content-addressed audio) + schema validation. Consumed by oída, germ backend,
  algophony pipelines.
- JavaScript/TypeScript: `@earworm/core` + `@earworm/sdk-js` for germ UI / algophony dashboard.

Concurrency: SQLite WAL mode; a small local service can front the store later if multi-writer
contention appears. For now, single-machine, library-level access with WAL is sufficient.
