# API Schema Migrations

Owner: `team-runtime`

This directory owns operator guidance for Runtime API schema, generated client,
and common persisted artifact schema migrations that affect supported
consumers.

## Covered Surfaces

- `schemas/runtime_api_v1.openapi.json`
- `packages/runtime-api-client/types.ts`
- `packages/runtime-api-client/canonicalRuntimeApiClient.ts`
- `packages/runtime-api-client/canonicalRuntimeApiClient.js`
- dashboard API types derived from Runtime OpenAPI
- common persisted manifests migrated through `polisyos.common.migrations`

## Compatibility Classes

- Additive: existing consumers keep working and generated clients can be
  refreshed after the OpenAPI snapshot lands.
- Compatible-breaking changes require an explicit consumer upgrade sequence
  before activation. Draft formats have no aliases or fallback. Apply the
  [release decision table](../../../docs/runbooks/migration-release-promotion.md#admission-before-and-after-first-publication)
  before serving the selected client and server generation.
- Breaking: release promotion requires migration-guide/runbook evidence before
  staging can advance to production.

## Operator Checks

- Run the Runtime API contract check before release promotion.
- Regenerate clients from the committed OpenAPI snapshot when the schema
  changes.
- Classify the OpenAPI diff in release evidence as additive,
  compatible-breaking, or breaking.
- For persisted artifact manifests, bind the Python helper to this class in
  `ops/migrations/migration-contracts.toml`.

## Capacity response transition

Treat the required comparison limits and run paper measurement basis as a
breaking change for strict readers. Check an older response without the basis
and the new response with a client that rejects unknown fields. Switch the
server, generated client and dashboard as one verified set. Preserve the
typed refusal on source loss. See the [client migration checks](../../../docs/reference/api/migration-guide.md#capacity-reports-and-reviewed-programs).

## Release Gate

`ops/release/promotion-gates.toml#api_schema_compatibility` blocks schema
promotion without current OpenAPI/client evidence and migration/runbook docs for
breaking changes.
