/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

import {
  AUDITUM_AKOUSMA_PROFILE_ID,
  AUDITUM_CORE_PROFILE_ID,
  AUDITUM_GOVERNANCE_PROFILE_ID,
  akousmaToAuditumLayers,
  buildAuditumAkousmaProfile
} from "@earworm/core";
import profileSchema from "@earworm/core/schemas/auditum-akousma-profile.schema.json" with { type: "json" };
import { compileContractSchema, schemaErrors } from "./listening-contracts.js";

const validateSchema = compileContractSchema(profileSchema);
const isFiniteJson = (value) => (
  typeof value === "number"
    ? Number.isFinite(value)
    : Array.isArray(value)
      ? value.every(isFiniteJson)
      : value && typeof value === "object"
        ? Object.values(value).every(isFiniteJson)
        : true
);

export function validateAuditumAkousmaProfile(value) {
  if (!isFiniteJson(value)) return ["<root>: profile must contain only finite JSON numbers"];
  return schemaErrors(validateSchema, value);
}

export {
  AUDITUM_AKOUSMA_PROFILE_ID,
  AUDITUM_CORE_PROFILE_ID,
  AUDITUM_GOVERNANCE_PROFILE_ID,
  buildAuditumAkousmaProfile,
  akousmaToAuditumLayers
};
