# Earworm

Earworm is a project-agnostic protocol and SDK for persistent listening in
agentic signal chains. It keeps audio events, intent, generation metadata,
analysis, user edits, agent actions, modulation, provenance, retention, and
render history in one queryable context chain.

Current version: JavaScript `0.9.1` and Python `akousma` `0.13.0` (see
[CHANGELOG.md](CHANGELOG.md) for release history). Supports listening circuits
and run memory (`earworm/listening-circuit/v1`, `earworm/run-memory/v1`,
[spec](spec/listening-circuit.md)), opt-in Akousma 1.9 representation
contracts and custody, and the opt-in `org.sonicfieldlabs.akousma/1` Auditum
Record (`auditum/1`, `v1.0-draft3`) profile bridge, append-only store overlays,
and external `.auditum` archive indexing (`[source]` `[unit-tested]`); producer
defaults remain schema `1.6`.

## Packages

| Package | Version | Purpose |
| --- | --- | --- |
| `@earworm/core` | 0.9.1 | Canonical TypeScript event/session and representation types, schemas (including `auditum-akousma-profile.schema.json`), event stores, state reconstruction, context queries, `org.sonicfieldlabs.akousma/1` profile helpers, and consent-gated manifest export. |
| `@earworm/sdk-js` | 0.9.1 | JavaScript client, existing akousma helpers, `org.sonicfieldlabs.akousma/1` profile builders/validators, opt-in representation, output, lineage and byte-admission validators, and listening circuits with run memory. |
| `akousma` | 0.13.0 | Python reference store with SQLite WAL concurrency, atomic audio publication, append-only `record_overlays`, unified `.auditum` archive indexing (`auditum` `0.3.0` / `v1.0-draft3` vendored offline), lossless `akousma` <-> `.auditum` bridge (`akousma.auditum_bridge` with `mode_frame`, `tier.category`, `representation_class`, `reconstructability`, fail-closed `auditum.policy/1` verification, and `source_genesis_ids` summaries), existing 1.7/1.8 admission, opt-in representation/1.9 validation, opt-in `RepresentationStore` custody, and listening circuits with run memory (`akousma.listening_circuit`). |
| `earworm-sdk-python` | 0.9.1 | Read-only Python helpers for Earworm fixtures and sessions. |

## Protocol capabilities

- Append-only events with wall-clock, project, and asset-time references.
- In-memory and JSONL stores with deterministic state reconstruction.
- Prompt, generation, asset, signal, analysis, alignment, modulation,
  automation, agent-action, and snapshot event families.
- Context-bundle queries scoped by assets, event types, time ranges, and
  retention policy.
- Manifest export with provenance, redaction, consent, policy, and audit
  records.
- Cross-package conformance fixtures and runnable integration examples.

## Akousma memory

An **akousma** is an open sonic-memory record. Spec v1.6 supports:

- content-addressed audio objects and portable source references;
- producer-owned listening namespaces;
- causal lineage and typed kinship;
- tags, summaries, consent, rights, and provenance;
- consent-scoped `location` and directed `capture` metadata;
- listening covenants and attributed withholding;
- zero or more attributable listenings per auditum, including their routes,
  pass/provenance references, influences, and contract references;
- addressable input, capture, inference, memory, output, disclosure, retention,
  and action decisions, including refusal before an audio asset exists;
- listening-only human or other attributable accounts without fabricated
  audio, provided raw-audio unavailability or non-retention is explicit;
- preserved disagreement, with an attributable note required before a
  disagreement is marked resolved;
- honest absence, scoped action authority and receipts, plus mechanically
  additive re-listening revisions that cannot overwrite an earlier account;
- explicit plural-listening versus ear-swarm declarations—parallelism alone
  never establishes a swarm;
- unknown top-level fields preserved for future producers.

The optional `auditum` block is the durable unit of accountable listening.
Here “tokenized” means structured, versioned, attributable, and addressable by
record id. It does not mean a financial or blockchain token. AKOÚŌ owns the
claim vocabulary; Earworm owns persistence, lineage, disagreement, authority,
absence, and revision.

The Python store implements `put`, `get`, filtered `query`, content-hash
recurrence, parents/children/ancestors/descendants, typed relations, tags,
locations, distance search, a tie-safe `changed_since` cursor, decision
queries, lossless listener-type and coarse record-class facets, branch-aware
revision heads, forget with content-free durable receipts, reindex, and verify.

## Listening Stack compatibility

| Component | Version / contract | Relationship |
| --- | --- | --- |
| [AKOÚŌ](https://github.com/sonicfieldlabs/akouo) | `akouo/v0.9` | Owns listening modes, claim attribution, context v2, provenance, passes, route decisions, ensembles, and covenant references. |
| [OÍDA](https://github.com/sonicfieldlabs/oida) | `oida/gateway/v0.6` | Reference producer. OÍDA keeps agent and human accounts attributable and persists them as linked, separately revisable akousmata. |
| [Akousmata](https://github.com/sonicfieldlabs/akousmata) | No version pinned | Reference navigator and accountability auditor over the Python store, including human-record revisions, listener facets, forgetting receipts, and true swarm semantics. |
| [GERM](https://github.com/sonicfieldlabs/germ) | No version pinned | Writes lineage-bearing generations and Earworm context exports. |
| [Algophony](https://github.com/sonicfieldlabs/algophony) | No version pinned | Uses Earworm context and akousma relations for traceable batch evaluation. |
| [ORAM](https://github.com/sonicfieldlabs/oram) | No version pinned | Does not write the protocol directly; ORAM audio can be captured into akousma records by OÍDA or GERM. |

Each project's current release is on [listening.md's Stack page](https://listening.md/stack).

## Quick start

Requirements: Node.js 22.23.4+ and pnpm 10.34.7+.

```bash
pnpm install --frozen-lockfile
pnpm check
```

`pnpm check` validates fixtures, builds packages, runs JS and conformance
tests, type-checks, lints, validates manifests, and runs all examples.

Use the Python akousma store from this checkout:

```bash
uv run --project packages/py-akousma --extra dev pytest -q packages/py-akousma/tests
```

Minimal Python example:

```python
from akousma import AkousmataStore, new_akousma

with AkousmataStore("./listening-store") as store:
    record = new_akousma(
        audio={"asset_id": "asset_example", "uri": "objects/example.wav"},
        originating_app="example",
        source_type="generated",
        summary="A short metallic recurrence",
        tags=["metal", "loop"],
    )
    store.put(record)
```

## Repository layout

```text
packages/core/          canonical contracts and event-store primitives
packages/sdk-js/        JavaScript SDK and akousma helpers
packages/sdk-python/    read-only Python session helpers
packages/py-akousma/    Python akousma store
docs/                   protocol, concepts, API, governance, and ADRs
examples/               runnable integrations
tests/conformance/      shared conformance vectors
scripts/                validation, tests, examples, and export tools
```

Akousma 1.8 is an opt-in delivery contract. Consumers must explicitly admit
`1.8.0`; Earworm never strips its extensions, relabels it as 1.7, or treats an
unavailable host validator as accepted evidence. See
[`spec/akousma-1.8.md`](spec/akousma-1.8.md).

## Documentation

The [representation contract](spec/representation-records.md) supports text as
primary sonic material and a completed textual work as output. It keeps
representation, origin, access, role, terms, and time basis independently
identified. Python and JavaScript use the same canonical schemas and shared
synthetic conformance cases. Existing versioned schemas are retained.

- [Concept overview](docs/concepts/overview.md)
- [Core API](docs/api/core.md)
- [Akousma spec v1.6](docs/akousma_spec_v1.md)
- [Akousmata store](docs/akousmata-store.md)
- [OÍDA gateway integration](docs/oida-gateway.md)
- [Schemas](docs/schemas/index.md)
- [Provenance and policy](docs/governance/provenance-and-policy.md)
- [Architecture decision: schemas are canonical](docs/adr/0001-json-schema-is-canonical.md)
- [Changelog](CHANGELOG.md)

## What does not exist yet

- **New versions by default.** Default constructors still write 1.6. Versions 1.7, 1.8 and 1.9
  require explicit consumer support. The existing store refuses 1.9 persistence until a
  matching `RepresentationStore` adapter is explicitly supplied. That opt-in
  adapter is implemented in this source; an unadapted store still refuses it.
- **An engine.** Earworm has no DSP engine and runs no transformation graph. Its graphs and recipes
  are contracts, and executing them is the application's work.
- **Writing from Python sessions.** `earworm-sdk-python` only reads.

## License and trademarks

Code is licensed under MPL-2.0. See [LICENSE](LICENSE). Project names and
branding are handled separately; see [TRADEMARKS.md](TRADEMARKS.md).

D5 local integration: [bundles](docs/bundles.md). Unreleased; no automatic publication.
