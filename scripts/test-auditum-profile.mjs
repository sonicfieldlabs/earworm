/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  AUDITUM_AKOUSMA_PROFILE_ID,
  akousmaToAuditumLayers,
  buildAuditumAkousmaProfile,
  validateAuditumAkousmaProfile
} from "../packages/sdk-js/src/index.js";
import {
  validateAuditumAkousmaProfile as validateCoreProfile
} from "../packages/core/dist/index.js";

const coreSchema = readFileSync(
  new URL("../packages/core/schemas/auditum-akousma-profile.schema.json", import.meta.url),
  "utf8"
);
const pySchema = readFileSync(
  new URL("../packages/py-akousma/akousma/auditum-akousma-profile.schema.json", import.meta.url),
  "utf8"
);
assert.equal(coreSchema, pySchema, "auditum-akousma-profile.schema.json mirror must match byte-for-byte");

const loadFixture = (rel) => JSON.parse(readFileSync(new URL(`../${rel}`, import.meta.url), "utf8"));

const covenantRec = loadFixture("tests/fixtures/oida-covenant-listen.akousma.json");
const covenantBuilt = buildAuditumAkousmaProfile(covenantRec);
assert.equal(covenantBuilt.profile.profile, AUDITUM_AKOUSMA_PROFILE_ID);
assert.deepEqual(covenantBuilt.logical_ids, [`urn:sfl:akousma:${covenantRec.akousma_id}`]);
assert.equal(covenantBuilt.profile.covenant.content_included, false);
assert.equal(validateAuditumAkousmaProfile(covenantBuilt.profile).length, 0);
assert.equal(validateCoreProfile(covenantBuilt.profile).length, 0);
assert.ok(covenantBuilt.disclosures.some((d) => d.category === "location"), "location isolated to disclosure");
assert.ok(covenantBuilt.disclosures.some((d) => d.payload.audio_uri), "local audio.uri isolated to disclosure");

// Reject raw covenant prose fields in profile validation
const badCovProfile = structuredClone(covenantBuilt.profile);
badCovProfile.covenant.text = "verbatim private covenant prose";
assert.ok(validateAuditumAkousmaProfile(badCovProfile).length > 0, "covenant prose must be rejected");

const badCovIncluded = structuredClone(covenantBuilt.profile);
badCovIncluded.covenant.content_included = true;
assert.ok(validateAuditumAkousmaProfile(badCovIncluded).length > 0, "content_included=true must be rejected");

// Accountable listening with disagreement produces encounter + observations + dispute layers
const accountable = loadFixture("tests/fixtures/oida-accountable-listen.akousma.json");
const layersBundle = akousmaToAuditumLayers(accountable);
assert.equal(layersBundle.layers[0].kind, "encounter");
assert.equal(layersBundle.layers.filter((l) => l.kind === "observation").length, 2);
assert.equal(layersBundle.layers.filter((l) => l.kind === "dispute").length, 1);
assert.equal(validateAuditumAkousmaProfile(layersBundle.profile).length, 0);

// Decision-only capture refusal & listening-only no-audio & 1.9 representation records
for (const rel of [
  "tests/fixtures/oida-capture-refusal.akousma.json",
  "tests/fixtures/human-listening-only.akousma.json",
  "tests/contracts/representations/record-19.json"
]) {
  const rec = loadFixture(rel);
  const res = akousmaToAuditumLayers(rec);
  assert.equal(validateAuditumAkousmaProfile(res.profile).length, 0, `${rel} profile should validate`);
  assert.equal(res.layers[0].kind, "encounter");
}

// Private answers isolated out of public profile into Merkle-isolated disclosure
const withPrivate = structuredClone(accountable);
withPrivate.annotations._private_answers = { speaker: "do not expose" };
const privBuilt = buildAuditumAkousmaProfile(withPrivate);
assert.equal(privBuilt.profile.annotations._private_answers, undefined);
assert.ok(privBuilt.disclosures.some((d) => d.category === "private_note"));

console.log("auditum akousma profile: schema parity, privacy isolation, covenant prose refusal, and v1.3-v1.9 layer mapping passed");

assert.ok(validateCoreProfile({ ...covenantBuilt.profile, unexpected: true }).length);
assert.equal(covenantBuilt.legacy_source_sha256, "22d18860e122b3ad132e2d20b44e3ebe9eb03f3bc865914c4a2a362e747cea11");
assert.equal(layersBundle.layers[0].legacy_digests[0].canonicalization, "rfc8785-jcs");
const harbor = loadFixture("tests/fixtures/oida-harbor-series.akousma.json");
assert.deepEqual(buildAuditumAkousmaProfile(harbor).profile.audio_meta.media, harbor.audio.media);
const research = loadFixture("tests/contracts/evolution/research.json");
assert.equal("tags" in buildAuditumAkousmaProfile(research).profile, "tags" in research);
const protectedRecord = structuredClone(accountable);
protectedRecord.extensions = {
  "akousmata.app": { human_record: { privacy: "private", owner_listener_id: "private-identity" } },
  "oida.native-policy": { covenant: { id: "ref", prose: "private-policy" } },
  nested: [{ location: { label: "private-place" }, human_akousma_id: "private-link" }]
};
protectedRecord.summary = "private-prose";
const projected = JSON.stringify(akousmaToAuditumLayers(protectedRecord).layers);
for (const sensitive of ["private-identity", "private-place", "private-policy", "private-link", "private-prose"]) {
  assert.ok(!projected.includes(sensitive));
}
