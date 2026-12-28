/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

import { strict as assert } from "node:assert";
import { readFileSync } from "node:fs";
import {
  EarwormClient,
  InMemoryEventStore,
  createSession,
  createAkousma,
  createAuditum,
  createRouteDecision,
  akousmaRelation,
  addListening,
  listenerTypes,
  recordClass,
  revisionOf,
  akousmaShapeErrors,
  germImportUrl,
  newAkousmaId
} from "../packages/sdk-js/src/index.js";

const policy = {
  mode: "project_lifetime",
  local_only: true,
  redaction: {
    sensitive_fields: [],
    agent_safe_omissions: []
  }
};

const client = EarwormClient.create({
  session_id: "sess_sdk_001",
  app_id: "sdk-test",
  policy,
  created_at: "2026-05-25T19:00:00.000Z"
});

client.ingestPrompt({
  event_id: "evt_sdk_prompt_001",
  prompt: "close and breathy",
  time: { wall_clock: "2026-05-25T19:00:01.000Z" }
});

const bundle = client.queryContext({ include: ["prompt"] });

assert.equal(client.session_id, "sess_sdk_001");
assert.equal(client.events.length, 1);
assert.equal(bundle.events.length, 1);
assert.equal(client.exportManifest({ manifest_id: "manifest_sdk_001" }).manifest_id, "manifest_sdk_001");

const storeBackedSession = createSession({
  session_id: "sess_sdk_store_001",
  app_id: "sdk-store-test",
  policy,
  created_at: "2026-05-25T19:10:00.000Z"
});
const storeBacked = new InMemoryEventStore(storeBackedSession);
const storeBackedClient = new EarwormClient({ store: storeBacked });
storeBackedClient.append({
  event_id: "evt_sdk_store_prompt_001",
  session_id: "sess_sdk_store_001",
  type: "prompt.ingested",
  time: { wall_clock: "2026-05-25T19:10:01.000Z" },
  source: { actor: "user" },
  payload: { prompt: "store-backed client" },
  reversible: false,
  parent_event_ids: []
});
assert.equal(storeBackedClient.session_id, "sess_sdk_store_001");
assert.equal(storeBackedClient.events.length, 1);

// ── akousma helpers ──

const parent = createAkousma({
  audio: { asset_id: "cap_1", uri: "akousmata://objects/x.wav", duration_seconds: 8 },
  originatingApp: "oida",
  sourceType: "recorded",
  origin: "live-input",
  listening: { "akouo.describe": { summary: "warm synthesizer drone" } },
  tags: ["drone"]
});
assert.equal(akousmaShapeErrors(parent).length, 0);
assert.ok(parent.akousma_id.startsWith("akm_"));
assert.equal(parent.provenance.originating_app, "oida");

const child = createAkousma({
  audio: { asset_id: "gen_1" },
  originatingApp: "germ",
  sourceType: "generated",
  origin: "generated",
  parentAkousmaIds: [parent.akousma_id],
  operation: "transform",
  prompt: "make it metallic",
  model: "stable-audio-3"
});
assert.deepEqual(child.lineage.parent_akousma_ids, [parent.akousma_id]);
assert.equal(child.lineage.prompt, "make it metallic");

assert.ok(akousmaShapeErrors({ akousma_id: "x" }).length > 0);
assert.ok(
  akousmaShapeErrors({ ...parent, provenance: { ...parent.provenance, source_type: "bogus" } }).length > 0
);

// v1.1: summary, typed relations, listening envelope
const sibling = createAkousma({
  audio: { asset_id: "cap_2" },
  originatingApp: "oida",
  summary: "same drone, one year later",
  relations: [akousmaRelation("series_with", parent.akousma_id, "same position, later take")]
});
assert.equal(akousmaShapeErrors(sibling).length, 0);
assert.equal(sibling.summary, "same drone, one year later");
assert.deepEqual(sibling.lineage.relations, [
  { type: "series_with", target_akousma_id: parent.akousma_id, note: "same position, later take" }
]);
assert.deepEqual(sibling.lineage.parent_akousma_ids, []);

assert.throws(() => akousmaRelation("cousin_of", parent.akousma_id));
assert.ok(
  akousmaShapeErrors({
    ...sibling,
    lineage: { ...sibling.lineage, relations: [{ type: "series_with" }] }
  }).length > 0
);

addListening(sibling, "akouo.memory-lineage-listening", { main_reading: "recurrence" }, {
  contract: "akouo/v0.6",
  summary: "second in series"
});
assert.equal(sibling.listening["akouo.memory-lineage-listening"].contract, "akouo/v0.6");
assert.deepEqual(sibling.listening["akouo.memory-lineage-listening"].payload, { main_reading: "recurrence" });
assert.equal(akousmaShapeErrors(sibling).length, 0);

assert.equal(
  germImportUrl("http://127.0.0.1:5178/", parent.akousma_id, "lineage"),
  `http://127.0.0.1:5178/import?akousma=${parent.akousma_id}&mode=lineage`
);
assert.throws(() => germImportUrl("http://x", "akm_1", "bogus"));

// v1.2: location, capture, open records
const walk = createAkousma({
  audio: { asset_id: "walk_1" },
  originatingApp: "oida",
  origin: "live-input",
  location: { lat: 6.2442, lon: -75.5812, label: "río Medellín", source: "gps" },
  capture: { direction: "past", seconds: 30, trigger: "remote-ear" }
});
assert.equal(akousmaShapeErrors(walk).length, 0);
assert.equal(walk.location.lat, 6.2442);
assert.equal(walk.capture.direction, "past");
assert.ok(akousmaShapeErrors({ ...walk, location: { lat: 123, lon: 0 } }).length > 0);
assert.ok(akousmaShapeErrors({ ...walk, capture: { direction: "sideways" } }).length > 0);
assert.throws(() =>
  createAkousma({ audio: { asset_id: "x" }, originatingApp: "oida", location: { lat: 91, lon: 0 } })
);
assert.throws(() =>
  createAkousma({ audio: { asset_id: "x" }, originatingApp: "oida", capture: { direction: "sideways" } })
);
assert.equal(akousmaShapeErrors({ ...walk, weather: "light rain" }).length, 0);

// v1.3: the covenant — under which ethics this was listened
const sovereign = createAkousma({
  audio: { asset_id: "cov_1" },
  originatingApp: "oida",
  origin: "live-input",
  covenant: {
    id: "river-covenant/2",
    contract: "akouo/v0.7",
    extends: ["algophonya/v7"],
    withheld: [{ rule: "do_not_reveal", subject: "transcript", count: 1 }],
    commitments: 1
  }
});
assert.equal(akousmaShapeErrors(sovereign).length, 0);
assert.equal(sovereign.covenant.id, "river-covenant/2");
assert.ok(akousmaShapeErrors({ ...sovereign, covenant: { name: "no id" } }).length > 0);
assert.ok(akousmaShapeErrors({ ...sovereign, covenant: { id: "x", commitments: -2 } }).length > 0);
assert.throws(() =>
  createAkousma({ audio: { asset_id: "x" }, originatingApp: "oida", covenant: { name: "no id" } })
);

const covenantCases = JSON.parse(readFileSync(new URL("../tests/contracts/covenant-cases.json", import.meta.url)));
for (const { name, covenant, valid } of covenantCases) {
  const create = () => createAkousma({ audio: { asset_id: "cov" }, originatingApp: "oida", covenant });
  if (valid) assert.deepEqual(create().covenant, covenant, name);
  else assert.throws(create, /covenant/, name);
  for (let minor = 3; minor <= 9; minor++) {
    const record = { ...sovereign, schema_version: `1.${minor}.0`, covenant };
    assert.equal(akousmaShapeErrors(record).length === 0, valid, `${record.schema_version}: ${name}`);
  }
}
console.log(`covenant: ${covenantCases.length} shared cases passed across 1.3–1.9`);

// v1.4: accountable auditums preserve plural listening and scoped authority
const accountable = createAkousma({
  audio: { asset_id: "auditum_1" },
  originatingApp: "oida",
  auditum: createAuditum({
    listenings: [
      {
        listening_id: "lst_signal",
        listener_id: "oida-signal",
        listener_type: "agent",
        created_at: "2026-07-22T12:00:00Z",
        report_namespace: "oida.signal",
        contract: "akouo/v0.9",
        route: ["signal-inspection-listening"]
      },
      {
        listening_id: "lst_object",
        listener_id: "akouo-object",
        listener_type: "agent",
        created_at: "2026-07-22T12:00:01Z",
        report_namespace: "akouo.acoulogical-object-listening",
        contract: "akouo/v0.9",
        route: ["acoulogical-object-listening"]
      }
    ],
    disagreements: [
      {
        id: "dis_source",
        subject: "source identity",
        listening_ids: ["lst_signal", "lst_object"],
        positions: [
          { listening_id: "lst_signal", statement: "Source is undetermined", claim_category: "undetermined" },
          { listening_id: "lst_object", statement: "Source identity is bracketed", claim_category: "interpreted" }
        ],
        status: "preserved"
      }
    ],
    honestAbsences: [
      { id: "abs_audio", kind: "not_retained", subject: "raw audio", attributed_to: "local retention boundary", count: 1 }
    ],
    actions: [
      {
        action_id: "act_relisten",
        proposal: "Recommend a calibrated re-listening",
        status: "proposed",
        authority: {
          mode: "recommend",
          scopes: ["recommend_next_listening"],
          requires_confirmation: true,
          reversible: true
        }
      }
    ],
    routeDecisions: [
      createRouteDecision({
        decisionId: "decision-listen-1",
        gate: "inference",
        outcome: "proceed",
        subject: "accountable listening pass",
        reason: "The user requested an observe-only pass.",
        actor: "oida-router",
        listeningId: "lst_signal",
        producerContract: "akouo/v0.9"
      })
    ]
  })
});
assert.equal(accountable.schema_version, "1.6.0");
assert.equal(accountable.auditum.contract, "earworm/auditum/v2");
assert.equal(accountable.auditum.listenings.length, 2);
assert.equal(accountable.auditum.route_decisions.length, 1);
assert.equal(accountable.auditum.disagreements[0].status, "preserved");
assert.equal(akousmaShapeErrors(accountable).length, 0);
assert.throws(() => createAuditum({ listenings: [] }));
assert.throws(() => createAuditum({
  listenings: accountable.auditum.listenings,
  disagreements: [{
    ...accountable.auditum.disagreements[0],
    status: "resolved"
  }],
  routeDecisions: accountable.auditum.route_decisions
}), /resolution_note/);
assert.doesNotThrow(() => createAuditum({
  listenings: accountable.auditum.listenings,
  disagreements: [{
    ...accountable.auditum.disagreements[0],
    status: "resolved",
    resolution_note: "Resolved by a named source log supplied after both passes."
  }],
  routeDecisions: accountable.auditum.route_decisions
}));

const captureRefusal = createAkousma({
  originatingApp: "oida",
  sourceType: "unknown",
  origin: "live-input",
  subject: "quiet-hours capture request",
  auditum: createAuditum({
    listenings: [],
    routeDecisions: [
      createRouteDecision({
        decisionId: "decision-capture-1",
        gate: "capture",
        outcome: "refuse",
        subject: "audio capture",
        reason: "Quiet hours close the ear before capture.",
        actor: "covenant-gate",
        covenantRef: "quiet-hours/1",
        requiresConfirmation: false
      })
    ],
    honestAbsences: [
      { id: "absence-capture-1", kind: "refused", subject: "audio capture", attributed_to: "quiet-hours/1", count: 1 }
    ]
  })
});
assert.equal(captureRefusal.audio, undefined);
assert.equal(akousmaShapeErrors(captureRefusal).length, 0);
assert.equal(recordClass(captureRefusal), "decision_only");

// v1.6: listening-only records and lossless listener classification
const sharedListeningOnlyFixture = JSON.parse(readFileSync(
  new URL("../tests/fixtures/human-listening-only.akousma.json", import.meta.url),
  "utf8"
));
assert.equal(akousmaShapeErrors(sharedListeningOnlyFixture).length, 0);
assert.deepEqual(listenerTypes(sharedListeningOnlyFixture), ["human"]);
assert.equal(recordClass(sharedListeningOnlyFixture), "human");

const listeningOnly = createAkousma({
  originatingApp: "akousmata",
  sourceType: "unknown",
  origin: "live-input",
  subject: "night insects heard from an open window",
  listening: sharedListeningOnlyFixture.listening,
  auditum: sharedListeningOnlyFixture.auditum
});
assert.equal(listeningOnly.audio, undefined);
assert.equal(akousmaShapeErrors(listeningOnly).length, 0);
assert.deepEqual(listenerTypes(listeningOnly), ["human"]);
assert.equal(recordClass(listeningOnly), "human");

const noRawAudioAbsence = structuredClone(sharedListeningOnlyFixture.auditum);
noRawAudioAbsence.honest_absences = [];
assert.throws(() => createAkousma({
  originatingApp: "akousmata",
  subject: "ambiguous unrecorded listening",
  auditum: noRawAudioAbsence
}), /raw-audio absence/);
assert.ok(akousmaShapeErrors({
  ...sharedListeningOnlyFixture,
  auditum: noRawAudioAbsence
}).length > 0);

const mixed = structuredClone(accountable);
mixed.auditum.listenings = [
  { ...mixed.auditum.listenings[0], listener_type: "human" },
  { ...mixed.auditum.listenings[1], listener_type: "agent" }
];
assert.deepEqual(listenerTypes(mixed), ["human", "agent"]);
assert.equal(recordClass(mixed), "hybrid");

const ecological = structuredClone(accountable);
ecological.auditum.listenings = [
  { ...ecological.auditum.listenings[0], listener_type: "sensor" },
  { ...ecological.auditum.listenings[1], listener_type: "habitat" }
];
assert.deepEqual(listenerTypes(ecological), ["sensor", "habitat"]);
assert.equal(recordClass(ecological), "plural_other");
assert.equal(recordClass(parent), "legacy");
assert.equal(revisionOf(parent), null);
assert.equal(revisionOf({ auditum: { revision: { revises_akousma_id: parent.akousma_id } } }), parent.akousma_id);

const ids = new Set(Array.from({ length: 50 }, () => newAkousmaId()));
assert.equal(ids.size, 50);

// Non-finite numbers and negative accuracy/seconds are rejected in location and capture blocks.
for (const bad of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
  assert.throws(() => createAkousma({ audio: { asset_id: "a" }, originatingApp: "t", location: { lat: bad, lon: 0 } }));
  assert.throws(() => createAkousma({ audio: { asset_id: "a" }, originatingApp: "t", location: { lat: 0, lon: bad } }));
  assert.throws(() => createAkousma({ audio: { asset_id: "a" }, originatingApp: "t", location: { lat: 0, lon: 0, accuracy_m: bad } }));
  assert.throws(() => createAkousma({ audio: { asset_id: "a" }, originatingApp: "t", location: { lat: 0, lon: 0, altitude_m: bad } }));
  assert.throws(() => createAkousma({ audio: { asset_id: "a" }, originatingApp: "t", capture: { direction: "past", seconds: bad } }));
}
assert.throws(() => createAkousma({ audio: { asset_id: "a" }, originatingApp: "t", location: { lat: 0, lon: 0, accuracy_m: -1 } }));

console.log("test: sdk-js client passed (incl. akousma helpers)");
