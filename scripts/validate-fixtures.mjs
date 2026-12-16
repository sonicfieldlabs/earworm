/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

import assert from "node:assert/strict";
import { readdir, readFile } from "node:fs/promises";
import { basename, join } from "node:path";

const root = new URL("..", import.meta.url).pathname;
const schemaDir = join(root, "packages/core/schemas");

async function readJson(path) {
  return JSON.parse(await readFile(path, "utf8"));
}

async function loadSchemas() {
  const files = (await readdir(schemaDir)).filter((file) => file.endsWith(".schema.json"));
  const schemas = new Map();

  for (const file of files) {
    const schema = await readJson(join(schemaDir, file));
    assertSupportedSchema(schema, file);
    schemas.set(file, schema);
    schemas.set(schema.$id, schema);
  }

  return schemas;
}

function assertSupportedSchema(schema, label, path = "$") {
  const supported = new Set([
    "$schema",
    "$id",
    "$ref",
    "$defs",
    "allOf",
    "anyOf",
    "if",
    "then",
    "else",
    "not",
    "title",
    "description",
    "type",
    "const",
    "required",
    "additionalProperties",
    "properties",
    "items",
    "contains",
    "enum",
    "minLength",
    "maxLength",
    "pattern",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minimum",
    "exclusiveMinimum",
    "maximum"
  ]);

  for (const key of Object.keys(schema)) {
    if (!supported.has(key)) {
      throw new Error(`${label} ${path}: unsupported schema keyword ${key}`);
    }
  }

  for (const [key, childSchema] of Object.entries(schema.properties ?? {})) {
    assertSupportedSchema(childSchema, label, `${path}.properties.${key}`);
  }
  for (const [key, childSchema] of Object.entries(schema.$defs ?? {})) {
    assertSupportedSchema(childSchema, label, `${path}.$defs.${key}`);
  }
  if (schema.items) {
    assertSupportedSchema(schema.items, label, `${path}.items`);
  }
  if (schema.contains) {
    assertSupportedSchema(schema.contains, label, `${path}.contains`);
  }
  for (const [index, childSchema] of (schema.anyOf ?? []).entries()) {
    assertSupportedSchema(childSchema, label, `${path}.anyOf[${index}]`);
  }
  for (const [index, childSchema] of (schema.allOf ?? []).entries()) {
    assertSupportedSchema(childSchema, label, `${path}.allOf[${index}]`);
  }
  for (const key of ["if", "then", "else", "not"]) {
    if (key in schema) assertSupportedSchema(schema[key], label, `${path}.${key}`);
  }
}

function resolvePointer(document, pointer) {
  return pointer.split("/").slice(1).reduce((value, segment) => {
    const key = segment.replaceAll("~1", "/").replaceAll("~0", "~");
    return value?.[key];
  }, document);
}

function validate(schema, value, schemas, path = "$", rootSchema = schema) {
  if (schema === false) return [`${path}: disallowed by schema`];
  if (schema === true) return [];
  const errors = [];

  for (const branch of schema.allOf ?? []) {
    errors.push(...validate(branch, value, schemas, path, rootSchema));
  }

  if ("if" in schema) {
    const matches = validate(schema.if, value, schemas, path, rootSchema).length === 0;
    const branch = matches ? schema.then : schema.else;
    if (branch !== undefined) errors.push(...validate(branch, value, schemas, path, rootSchema));
  }
  if ("not" in schema && validate(schema.not, value, schemas, path, rootSchema).length === 0) {
    errors.push(`${path}: matched a forbidden schema`);
  }

  if (schema.anyOf) {
    const branchErrors = schema.anyOf.map((branch) => validate(branch, value, schemas, path, rootSchema));
    if (!branchErrors.some((branch) => branch.length === 0)) {
      errors.push(`${path}: expected one valid anyOf branch`);
      errors.push(...(branchErrors[0] ?? []));
    }
  }

  if (schema.$ref) {
    const [documentRef, fragment] = schema.$ref.split("#", 2);
    const document = documentRef
      ? schemas.get(documentRef) ?? schemas.get(basename(documentRef))
      : rootSchema;
    const ref = fragment ? resolvePointer(document, `/${fragment.replace(/^\//, "")}`) : document;
    if (!ref) {
      return [`${path}: unresolved schema ref ${schema.$ref}`];
    }
    errors.push(...validate(ref, value, schemas, path, document));
  }

  if (schema.type) {
    const actual = Array.isArray(value) ? "array" : value === null ? "null" : typeof value;
    const allowedTypes = Array.isArray(schema.type) ? schema.type : [schema.type];
    if (allowedTypes.includes("integer") && Number.isInteger(value)) {
      // Valid integer; it is also a JSON number.
    } else if (allowedTypes.includes(actual)) {
      // Exact JSON type match.
    } else if (schema.type === "integer") {
      if (!Number.isInteger(value)) {
        errors.push(`${path}: expected integer, got ${actual}`);
        return errors;
      }
    } else if (schema.type === "number") {
      if (typeof value !== "number" || Number.isNaN(value)) {
        errors.push(`${path}: expected number, got ${actual}`);
        return errors;
      }
    } else {
      errors.push(`${path}: expected ${allowedTypes.join(" or ")}, got ${actual}`);
      return errors;
    }
  }

  if ("const" in schema && value !== schema.const) {
    errors.push(`${path}: expected ${JSON.stringify(schema.const)}, got ${JSON.stringify(value)}`);
  }

  if (schema.enum && !schema.enum.includes(value)) {
    errors.push(`${path}: expected one of ${schema.enum.join(", ")}, got ${JSON.stringify(value)}`);
  }

  if (typeof value === "number") {
    if (typeof schema.exclusiveMinimum === "number" && value <= schema.exclusiveMinimum) {
      errors.push(`${path}: expected > ${schema.exclusiveMinimum}, got ${value}`);
    }
    if (typeof schema.minimum === "number" && value < schema.minimum) {
      errors.push(`${path}: expected >= ${schema.minimum}, got ${value}`);
    }
    if (typeof schema.maximum === "number" && value > schema.maximum) {
      errors.push(`${path}: expected <= ${schema.maximum}, got ${value}`);
    }
  }

  if (typeof value === "string" && typeof schema.minLength === "number" && value.length < schema.minLength) {
    errors.push(`${path}: expected at least ${schema.minLength} characters`);
  }
  if (typeof value === "string" && schema.maxLength !== undefined && [...value].length > schema.maxLength) errors.push(`${path}: exceeds maximum string length`);
  if (typeof value === "string" && typeof schema.pattern === "string" && !new RegExp(schema.pattern).test(value)) {
    errors.push(`${path}: expected to match ${schema.pattern}`);
  }

  if (schema.required && value && typeof value === "object" && !Array.isArray(value)) {
    for (const key of schema.required) {
      if (!(key in value)) {
        errors.push(`${path}.${key}: required property missing`);
      }
    }
  }

  if (value && typeof value === "object" && !Array.isArray(value)) {
    if (schema.additionalProperties === false) {
      const allowed = new Set(Object.keys(schema.properties ?? {}));
      for (const key of Object.keys(value)) {
        if (!allowed.has(key)) {
          errors.push(`${path}.${key}: additional property not allowed`);
        }
      }
    }

    for (const [key, childSchema] of Object.entries(schema.properties ?? {})) {
      if (key in value) {
        errors.push(...validate(childSchema, value[key], schemas, `${path}.${key}`, rootSchema));
      }
    }
  }

  if (schema.type === "array") {
    if (schema.minItems !== undefined && value.length < schema.minItems) {
      errors.push(`${path}: expected at least ${schema.minItems} items`);
    }
    if (schema.maxItems !== undefined && value.length > schema.maxItems) {
      errors.push(`${path}: expected at most ${schema.maxItems} items`);
    }
    if (schema.uniqueItems === true) {
      const serialized = value.map((item) => JSON.stringify(item));
      if (new Set(serialized).size !== serialized.length) {
        errors.push(`${path}: expected unique items`);
      }
    }
    if (schema.items) {
      value.forEach((item, index) => {
        errors.push(...validate(schema.items, item, schemas, `${path}[${index}]`, rootSchema));
      });
    }
    if (schema.contains && !value.some((item, index) => validate(schema.contains, item, schemas, `${path}[${index}]`, rootSchema).length === 0)) {
      errors.push(`${path}: expected at least one item matching contains`);
    }
  }

  return errors;
}

function assertValid(label, schema, value, schemas) {
  const errors = validate(schema, value, schemas);
  if (errors.length > 0) {
    throw new Error(`${label} failed validation:\n${errors.join("\n")}`);
  }
}

function assertKnownPayloads(label, event, schemas) {
  if (event.payload?.intent) {
    assertValid(`${label} modulation intent`, schemas.get("modulation-intent.schema.json"), event.payload.intent, schemas);
  }
  if (event.payload?.lane) {
    assertValid(`${label} automation lane`, schemas.get("automation-lane.schema.json"), event.payload.lane, schemas);
  }
  for (const frame of event.payload?.frames ?? []) {
    assertValid(`${label} analysis frame ${frame.frame_id}`, schemas.get("analysis-frame.schema.json"), frame, schemas);
  }
  if (event.payload?.packet) {
    assertValid(`${label} signal packet`, schemas.get("signal-packet.schema.json"), event.payload.packet, schemas);
  }
}

function assertSessionIntegrity(label, session) {
  const eventIds = new Set(session.events.map((event) => event.event_id));
  const provenanceIds = new Set(session.provenance.map((record) => record.provenance_id));

  for (const event of session.events) {
    for (const parentId of event.parent_event_ids ?? []) {
      if (!eventIds.has(parentId)) {
        throw new Error(`${label}: ${event.event_id} references missing parent ${parentId}`);
      }
    }
    if (event.provenance_id && !provenanceIds.has(event.provenance_id)) {
      throw new Error(`${label}: ${event.event_id} references missing provenance ${event.provenance_id}`);
    }
  }

  for (const asset of session.assets) {
    if (asset.provenance_id && !provenanceIds.has(asset.provenance_id)) {
      throw new Error(`${label}: ${asset.asset_id} references missing provenance ${asset.provenance_id}`);
    }
  }
}

const schemas = await loadSchemas();
// Check the version gate independently from the deployment's other required fields.
const deployment = schemas.get("model-deployment.schema.json");
for (const version of [1, 2]) {
  for (const hasProfile of [true, false]) {
    const sample = { contract: `earworm/model-deployment/v${version}` };
    if (hasProfile) sample.profile = {};
    const errors = validate({ allOf: deployment.allOf }, sample, schemas, "$", deployment);
    assert.equal(errors.length === 0, hasProfile === (version === 2), JSON.stringify(sample));
  }
}
const schemaBySuffix = {
  ".next-akousma.json": "akousma-1.7.schema.json",
  ".listening-context.json": "listening-context.schema.json",
  ".listening-access.json": "listening-access.schema.json",
  ".session.json": "earworm-session.schema.json",
  ".signal-packet.json": "signal-packet.schema.json",
  ".feature-stream-ref.json": "feature-stream-ref.schema.json",
  ".export-manifest.json": "export-manifest.schema.json",
  ".akousma.json": "akousma.schema.json",
  ".forgetting-receipt.json": "forgetting-receipt.schema.json"
};

const fixtureRoots = [
  join(root, "packages/core/fixtures"),
  join(root, "tests/fixtures")
];

let checked = 0;

for (const fixtureRoot of fixtureRoots) {
  const files = (await readdir(fixtureRoot)).filter((file) => file.endsWith(".json"));

  for (const file of files) {
    const suffix = Object.keys(schemaBySuffix).find((candidate) => file.endsWith(candidate));
    if (!suffix) {
      throw new Error(`${file}: no validation rule for fixture suffix`);
    }

    const schema = schemas.get(schemaBySuffix[suffix]);
    const value = await readJson(join(fixtureRoot, file));
    assertValid(file, schema, value, schemas);

    if (suffix === ".session.json") {
      assertSessionIntegrity(file, value);
      for (const event of value.events) {
        assertKnownPayloads(`${file} ${event.event_id}`, event, schemas);
      }
    }

    if (suffix === ".export-manifest.json") {
      for (const event of value.events) {
        assertKnownPayloads(`${file} ${event.event_id}`, event, schemas);
      }
    }

    checked += 1;
  }
}

console.log(`validate: ${checked} fixtures conform to current schemas`);
