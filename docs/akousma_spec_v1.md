# Akousma — the sonic memory record (spec v1.6 default; opt-in v1.7–v1.9)

> **akousma** (ἄκουσμα, "a thing heard"; plural **akousmata**) — one sound's memory:
> its audio, where it came from, what was heard in it, and how it relates to other sounds.
> The **akousmata** is the shared, cross-app store of all akousma records.

The akousma is the shared unit of sonic memory across the Sonic Field ecosystem —
**oída** (generative ears), **germ** (generative voice), and **algophony** (evaluation &
batch). It is an *envelope* that composes the granular Earworm protocol pieces
(`asset-ref`, `provenance-record`, `analysis-frame`, `earworm-event`, `earworm-session`)
into one queryable record "about a sound."

Canonical schema: [`packages/core/schemas/akousma.schema.json`](../packages/core/schemas/akousma.schema.json)
(`$id: https://earworm.dev/schemas/akousma.schema.json`, JSON Schema draft-07).

Spec v1.1 (Earworm v0.2) is additive over v1.0: records with `schema_version` `1.0.0`
remain valid. New in v1.1: top-level `summary`, typed `lineage.relations`,
`audio.media`, and provenance `capture_conditions` / `rights_note` /
`pipeline_effects`, plus a recommended envelope for `listening` entries.

Spec v1.2 (Earworm v0.3) is additive over v1.1: records with `schema_version` `1.0.0`
or `1.1.0` remain valid. New in v1.2: top-level `location` (where the sound was heard)
and `capture` (how the listening was triggered — past/future direction, window seconds),
plus the open-record rule: unknown top-level fields are tolerated and preserved, so the
record can keep growing new details without breaking older readers.

Spec v1.3 (Earworm v0.4) is additive over v1.2: all earlier records remain valid. New in
v1.3: the top-level `covenant` block — **under which ethics this was listened**. When a
hearing happens under a listening covenant (AKOÚŌ v0.7's sovereignty layer), the record
carries the covenant's identity (id, name, version, hash, `extends` lineage) and its
honest absence: which rules acted, what was withheld — counted and attributed to the rule
that asked for it, never described — and how many commitments the covenant carries. The
covenant's full text stays with its author; records stay export-safe by construction.

Spec v1.4 (Earworm v0.5) is additive over v1.3. The optional top-level
`auditum` block makes a hearing addressable without turning it into a flattened
answer. It retains one or more attributable listenings, their routes and
contract references, disagreements between them, honest absences, action
authority and receipts, and additive revision lineage. “Tokenized auditum” in
this specification means structured, versioned, and referenceable by
`akousma_id`; it has no financial or blockchain meaning.

Spec v1.5 (Earworm v0.6) remains compatible with every earlier v1 record and
adds `earworm/auditum/v2`. Route decisions are now addressable at the input,
capture, inference, memory, output, disclosure, retention, and action gates.
An input or capture refusal can be stored with a category-level `subject` and
no `audio` block because no audio asset was created. Current auditums may carry
pass, provenance, and decision references plus an explicit `ensemble`; several
listeners or routes remain plural listening unless they demonstrably redirect
one another. Forgetting removes the record while leaving a separate,
content-free `earworm/forgetting-receipt/v1` receipt in the store.

Spec v1.6 (Earworm v0.7) adds listening-only records without weakening the
audio boundary. A record may omit `audio` after listening only when it carries
a non-empty `subject`, an `earworm/auditum/v2` block with at least one
attributable listening, and an honest absence whose subject is `raw audio` and
whose kind is `unavailable` or `not_retained`. Decision-only records remain a
separate no-audio case: they have no listening pass and require a pre-capture
stop. The auditum contract remains v2. Stores index the complete listener-type
set, a coarse navigation class, and direct revision targets without changing
the canonical JSON record.

## Blocks

| Block | Meaning |
|---|---|
| `akousma_id` | Stable id for this record (`akm_` + 26-char base32, ULID-style). |
| `schema_version` | Semver of this record's shape (`1.6.0`; all v1.x records remain valid). |
| `created_at` | ISO-8601 UTC. |
| `session_id` | Optional link to the Earworm session this record was reconstructed from. |
| `summary` | *(v1.1)* One-line human-readable account of the sound for skimming and search. Audio has no skim affordance of its own — the summary is the record's answer to the demand of duration. |
| `subject` | *(v1.5; expanded v1.6)* Category-level object of an attempted or completed listening when no audio asset exists. It never contains withheld content. |
| `audio` | The sound: `asset_id`, `uri`, `content_hash`, `duration_seconds`, `sample_rate`, `channels`, `provenance_id`, and *(v1.1)* `media` (`container`, `codec`, `bit_depth`, `codec_history[]`). Required except for a decision-only record with a pre-capture stop, or a v1.6 listening-only record with attributable listening and an explicit unavailable/not-retained `raw audio` absence. |
| `provenance` | Where it came from: `source_type` (Earworm vocabulary: generated/recorded/imported/cloned/designed/unknown), `origin` (app-level: live-input/system-output/file/generated/unknown), `originating_app` (`oida`/`germ`/`algophony`), `device`, `provider`, `model_id`, `seed`, `consent_status`, and *(v1.1)* `capture_conditions`, `rights_note`, `pipeline_effects[]` (which of the seven technological effects — capture, telephony, acousmatization, amplification, phonofixation, phonogeneration, reshaping — the sound has passed through). Mirrors Earworm `provenance-record`. |
| `listening` | What was heard, **namespaced per producer**: `oida.signal`, `akouo.<skill>`, `oida.moss`, … Open object. *(v1.1 recommended envelope per entry:)* `{contract?, created_at, summary?, payload}` — `contract` pins the producer's contract (e.g. `akouo/v0.6`) so consumers know which claim discipline shaped the payload. |
| `lineage` | How it relates: `parent_akousma_ids[]` (the causal genealogy every app must understand), `operation`, `prompt`, `model`, `params`, `event_ids[]` linking to the Earworm event log, and *(v1.1)* `relations[]` — typed curatorial links (`variant_of`, `response_to`, `same_source_as`, `recurrence_of`, `series_with`, `compares_with`, `replaces`, `other`) with `target_akousma_id` and optional `note`. |
| `tags` / `annotations` | Free labels and user notes. |
| `extensions` | **Namespaced per-app** blocks so apps extend without breaking the core: `songid`, `algophony.eval`, `germ.*`, … Open object. |
| `location` | *(v1.2)* Where the sound was heard: `lat` / `lon` (required inside the block), `accuracy_m`, `altitude_m`, `label` (human place name), `source` (gps / network / manual / config / inferred), `captured_at`. Optional and consent-scoped — producers attach it only when the listener granted it; navigators may add or correct it afterwards. The listening map reads this block. |
| `capture` | *(v1.2)* How the listening was triggered: `direction` (`past` = the seconds already in the ring buffer when the trigger fired; `future` = the seconds recorded after it; `live` = an open-ended or manual session), `seconds` (window length), `trigger` (hotkey / remote-ear / mcp / dashboard / watcher / …), `armed_at`, `triggered_at`. Device and format detail stay in `provenance` / `audio`. |
| `covenant` | *(v1.3)* Under which ethics this was listened: the listening covenant's `id` (required inside the block), `name`, `version`, `contract` (e.g. `akouo/v0.7`), `sha256` of its source text, `extends` (declared lineage — manifestos, community protocols, parent covenants), `rules_applied`, `withheld[]` (`{rule, subject, count}` — honest absence: named by category, never described), `commitments` (count). Identity and consequences travel; the covenant's text stays with its author. |
| `auditum` | *(v1.5; expanded v1.6)* Durable accountable-listening index. Legacy contract `earworm/auditum/v1` remains valid. Current `earworm/auditum/v2` requires `route_decisions[]`, permits zero `listenings[]` only for a pre-capture stop, and permits a listening-only no-audio record only with attributable listening plus the canonical raw-audio absence. It references AKOÚŌ listening passes/provenance/decisions and producer reports in `listening`; it does not redefine AKOÚŌ claims. |

## Rules

1. **Lineage is the contract.** `parent_akousma_ids` + `event_ids` let any app reconstruct "what's
   behind a sound." oída, germ, and algophony all read and write this block identically.
2. **Listening is additive.** Producers write under their own namespace; nobody reshapes another's block.
   Prefer the v1.1 envelope (`contract`/`created_at`/`summary`/`payload`) so entries stay comparable.
3. **Extensions are namespaced; the record is open.** App-specific data goes in `extensions.<app>`,
   never in new top-level keys. *(v1.2)* Unknown top-level fields MUST be preserved — stores
   round-trip them verbatim — and MAY be ignored by consumers: a field a reader doesn't
   recognize is future vocabulary, not an error. Shared top-level vocabulary (like `summary`,
   `location`, `capture`) enters through this spec.
4. **Audio lives in the store, not the record.** `audio.uri` points into the akousmata store
   (`akousmata://objects/...`) or an absolute path; records stay small and portable.
5. **Provenance carries consent.** Exports for open research strip records whose `consent_status`
   is not `owned`/`licensed`/`public_domain`, and drop personal `listening`/`annotations`.
   `capture_conditions` and `rights_note` travel with the record: the conditions of capture follow
   the sound into every later context. *(v1.2)* `location` is dropped from open-research exports
   by default — where someone listens is as sensitive as what they heard.
6. **Parents are causal, relations are kinship.** `parent_akousma_ids` means "this sound was made
   from those"; `relations` means "this sound belongs with those" (variants, responses, recurrences,
   series). Never encode kinship as parenthood — it corrupts ancestry walks. The akousmata is not a
   pile of records but the network these two link kinds weave.
7. **Absence is information.** A dangling parent, a missing object, or an unreadable record is
   reported (store `verify()`), never silently dropped: a dead record is still lineage.
8. **Sovereignty is recorded.** *(v1.3)* A hearing made under a listening covenant carries the
   covenant's identity, and its withholding is honest absence: counted, named at category level,
   and attributed to the rule that asked for it — never described, and never conflated with
   `undetermined` (which means the evidence could not support a claim; withheld means the
   covenant declined it). Absence without attribution is indistinguishable from a bad ear;
   attribution is what makes it sovereignty. Consumers may filter, group, and audit by
   `covenant.id`; no consumer may reconstruct or guess at withheld content.
9. **Plural listening stays plural.** *(v1.4)* Every listening has its own id,
   listener, route, producer namespace, and contract. A disagreement records
   the participants' positions; a consumer may resolve it only with an
   attributable note and must never manufacture consensus by merging claims.
10. **Capability is not authority.** *(v1.4)* An action records its proposal,
    status, scoped authority, confirmation requirement, reversibility, and
    receipt. A listener's ability to detect, retain, reveal, or trigger
    something never grants permission to do so.
11. **Re-listening is revision, not overwrite.** *(v1.4)* A changed account is
    stored as a new akousma whose `auditum.revision.revises_akousma_id` points
    to the earlier record. Forgetting, refusal, withholding, non-retention,
    unavailability remain attributed absences; epistemic uncertainty remains
    an `undetermined` producer claim rather than an honest-absence kind.
12. **Coded silence is an addressable outcome.** *(v1.5)* Pause, defer,
    abstention, refusal, withholding, forgetting, and non-action carry a gate,
    subject, reason, time, actor, authority, and optional receipt. A refusal
    before capture is a complete record and must not fabricate an audio asset
    or listening pass.
13. **Listener count is not an ear swarm.** *(v1.5)* An `ear_swarm` ensemble
    requires at least one attributable influence edge, preserved permissions,
    preserved disagreements, and a dissolution rule. Otherwise the record may
    declare `plural_listening`, or simply retain separate listenings.
14. **Forgetting leaves only the operation's receipt.** *(v1.5)* The store
    removes the record and optionally unshared local audio, but retains a
    content-free receipt containing identifiers and deletion outcomes—not the
    forgotten summary, tags, location, URI, hash, or content. A forgotten id
    cannot be silently resurrected.
15. **No retained audio is not no listening.** *(v1.6)* A completed,
    attributable listening may survive without an audio asset. Its subject and
    auditum remain, while an honest absence says specifically that `raw audio`
    was `unavailable` or `not_retained`. This case must not fabricate an asset,
    and it must not be confused with a decision-only record whose ear never
    opened. Listener types remain canonical facets; the derived record class is
    only a navigation aid and never relabels community, institutional, sensor,
    habitat, other-animal, ensemble, or other listening.

## How each app uses it

- **oída** (generative ears): writes an akousma on every accepted listen, a linked listening-only akousma when a human account has no retained audio, and a decision-only akousma when input or capture is refused — `provenance.origin` = live-input /
  system-output / file; `listening` from the signal listener + MOSS + AKOÚŌ skills. The three UI
  buttons ("open as sound", "open as prompt", "explore lineage") hand an `akousma_id` to germ.
  *(v1.2)* oída fills `capture` on every triggered listen (direction past/future + seconds) and
  `location` when the capturing device grants it — the remote ear sends the phone's GPS fix.
- **germ** (generative voice): on every transform/generation, writes a new akousma whose
  `lineage.parent_akousma_ids` point at the source(s), with `operation`/`prompt`/`model`/`params`.
  Its lineage explorer walks `parent_akousma_ids`.
- **algophony** (evaluation & batch): queries the akousmata, writes `extensions["algophony.eval"]`,
  and produces sanitized open-research exports.

See [`akousmata-store.md`](./akousmata-store.md) for the shared store, and the Python reference
implementation in [`../packages/py-akousma`](../packages/py-akousma).


Opt-in extension contracts (existing producer defaults remain `1.6.0`):
- Spec 1.7 draft: [`../spec/akousma-1.7-draft.md`](../spec/akousma-1.7-draft.md)
- Spec 1.8 native evidence & spectral derivatives: [`../spec/akousma-1.8.md`](../spec/akousma-1.8.md)
- Spec 1.9 representation records & custody: [`../spec/representation-records.md`](../spec/representation-records.md)
