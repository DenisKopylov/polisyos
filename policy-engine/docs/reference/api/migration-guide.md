# Runtime API Migration Guide

Related reference: [REST API Reference](index.md), [Runtime API Versioning and
Deprecation Policy](versioning.md).

Freshness: 2026-12-17
Owner: `@runtime-owners`
Source of truth: `schemas/runtime_api_v1.openapi.json`, `src/polisyos/runtime/http/services/human_decision_contracts.py`, `src/polisyos/runtime/http/{app.py,mutation_policy.py,response_policies.py}`, and route handlers under `src/polisyos/runtime/http/routes/`
Source pin: Generated Runtime API contract blocks bind the OpenAPI snapshot and owning source by SHA-256.
The documentation gate checks the generated schema against the selected sources. Runtime behavior and deployment readiness require separate checks.
Validation:

- `PYTHONPATH=src:. uv run --extra runtime --extra ml python tools/ops_runners/runtime/check_runtime_api_contract.py`
- `uv run pytest -q tests/unit/runtime/http/test_runtime_api_authz.py tests/unit/runtime/http/test_runtime_api_write_path_hardening.py tests/unit/runtime/http/test_artifact_inspector_api.py tests/unit/runtime/http/test_api_maturity.py`

> Use this page when upgrading dashboard, SDK, or operator workflows from older
> runtime behavior to the hardened `/api/v1` contract.

## Current Client Expectations

| Surface                    | Old assumption                                       | Current contract                                                                                   |
| -------------------------- | ---------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| Authentication             | Local/dev could silently receive fixture identity    | Missing claims fail closed unless an explicit dev flag enables fixture identity                    |
| Artifact reads             | JSON preview was the implicit only mode              | Use content negotiation for preview vs raw bytes                                                   |
| Immutable artifact caching | Clients had to poll blindly                          | Use `ETag`, `Last-Modified`, and `Cache-Control`                                                   |
| High-fanout dashboards     | Fetch one run or artifact at a time                  | Prefer `POST /api/v1/runs/batch` and `POST /api/v1/artifacts/batch`                                |
| Lineage profile binding    | A lineage ID alone identifies the full artifact view | Send the selected artifact ref and run; admit trust only on an exact profile/run/origin/time match |
| Write retries              | Client retries could create duplicates               | Reuse `X-Idempotency-Key` on supported mutation routes                                             |
| Deprecation visibility     | Docs or release notes only                           | Watch `Deprecation`, `Sunset`, and `Link` headers                                                  |
| Live streams               | Polling/backpressure policy was implicit             | Respect `X-SSE-Flow-Control` and bounded server budgets                                            |

The committed OpenAPI snapshot is canonical for schema-described generated
client operations. Run live-stream routes are schema-hidden and should
not be treated as generated-client contract surface. This page does not freeze
an operation count; inspect the snapshot for its complete current set and route
owners for route-only operations.

## Optional deployment catalog input

The app factory accepts an optional typed catalog selector for deployments
that need candidate L1 reads from a snapshot root:

```python
from pathlib import Path

from polisyos.runtime.http import create_runtime_api_app
from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection

app = create_runtime_api_app(
    catalog_source_selection=CatalogServingSourceSelection(
        snapshot_root=Path("/srv/policyos/catalog-snapshot"),
        catalog_run_profile="prod_full",
    ),
)
```

The selected database defaults to
snapshot_root/datasets/graph/dataset_catalog.duckdb. A strictly relative
`database_relative_path` may name another existing native member below the
same snapshot root; no traversal, absolute member or member symlink is
admitted. `source_owner_root` optionally separates physical production-data
ownership from the code/epoch root. Its profile must agree
with catalog_run_profile; when the app option is omitted, the repository
default and existing behavior remain in force. A selected path is candidate
input only. It does not establish source provenance, publisher lineage,
profile coverage, freshness/currentness, or publication authority. This is
deployment configuration, not a client request or generated-client migration;
no client field changes are required. Historical registry artifacts stay
readable. Live explicit contexts without the complete baseline/overlay read
identity require a new selection and registry admission; they are not silently
upgraded or rewritten. A source change or uncheckpointed native WAL is a
source-state refusal, not evidence that the selected variable is absent.
The reader does not checkpoint or delete a caller's native files.

## Required Client Updates

### 1. Treat auth as fail-closed

- `GET /api/v1/auth/me` is no longer a safe way to "discover" a local fixture
  identity in normal runtime mode.

- Test/dev tooling that depends on fixture identities must enable the explicit
  development flag and must not assume production parity.
- Regenerate clients for the optional nullable `auth_session_revision` field.
  A client that caches authorized principal data can join the opaque value to
  the verified tenant, cell, and actor. Omission or null leaves that cache scope
  unestablished.

### 2. Add idempotency keys for write retries

For middleware-supported mutations, use `X-Idempotency-Key` where the route
documents that contract. Natural-language launch has a separate required
`Idempotency-Key` owner contract:

- send a stable key on every `POST /api/v1/control/runs/nl`, for every
  execution profile;
- retry only with the same authenticated principal and exact immutable request
  intent; never reuse a key for changed intent;
- after a lost or ambiguous reply, query
  `GET /api/v1/control/admission-attempts/by-idempotency-key` with the same
  key under the same authentication scope;
- treat a `404` lookup as unresolved, not proof that an attempt or provider
  event is absent.

`X-Idempotency-Key` is not a substitute for `Idempotency-Key` on this route.
The admission-attempt response also includes the shared owner purpose, route scope,
principal digest, normalized request-intent digest, and complete status history.
Clients preserve the key while producer status is unavailable. A refused attempt
can release it only when the provider-preflight producer explicitly reports
`no_call` before completion and the history and aggregate response include the exact typed `producer_no_call_reason` joined to the failure code; an
empty ledger or event list by itself never proves no call. A dev direct-admission
history is valid only with a concrete job and `not_applicable` settlement evidence.
The generic middleware response cache is intentionally skipped for natural-language
launches and run-bound predictive-calibration writes; each route replays only its
shared typed operation owner. Natural-language same-key recovery is served only
after the route validates its required key and immutable intent. Route-owner
requests remain subject to the per-tenant write quota; mutation audit remains active.

### 3. Prefer batch reads

Dashboard and operator clients should migrate from N+1 retrieval loops to:

- `POST /api/v1/runs/batch`
- `POST /api/v1/artifacts/batch`
- `POST /api/v1/lineage/batch`

#### Lineage batch selector mappings

For a release that adds `lineage_resolutions` to `POST /api/v1/lineage/batch`,
use a consumer-first rollout. Although the OpenAPI property is optional and
nullable, the candidate server emits it on every response and has no legacy
omission mode. The old strict Python `LineageBatchResponse` decoder rejects
the property, while the old dashboard Zod schema strips it and cannot use the
selector mapping.

1. Regenerate the OpenAPI snapshot, runtime API client, and dashboard types;
   update strict response decoders.
2. Provide and deploy a reader-only client revision while the prior server still
   omits the property. The current profile-aware dashboard path has no request
   feature gate and cannot serve as that reader-only revision.
3. Record the supported consumer set and verify upgraded readers before any
   server emits `lineage_resolutions` or selected-profile graph fields.

The profile-aware request shape is also rejected by the prior strict server, so
request emission must wait for server support. This sequence is a rollout
requirement, not a compatibility window. If a reader-only client, supported
consumer set, or coordinated request-emission order is not established, hold
server promotion. Selector mappings connect request selectors to returned graph
IDs; they do not establish trust or publication authority.

#### Run-bound selected-profile lineage

For a quantity tied to a run output, send `run_id` and one `selected_artifact_refs`
entry per `lineage_ids` entry. Use JSON `null` for an entry whose selected
profile is genuinely unavailable. The runtime binds a non-null ref to CAS
ownership and the selected manifest profile before authorization and, when a run
is supplied, requires exact identity with that run's selected decision packet.
A body hash alone does not prove that relationship.

A batch graph reports the selected ref, profile-binding status, producer
provenance (`run_output_ref` or `reader_materialized`), and source run. A null
ref remains `not_established` with no source-run claim and no trust grade.
Consumers should retain the source lineage status and expose profile-binding
status separately; admit trust metadata only when the lineage ID, complete
selected ref (including kind, media type, and manifest profile), source run,
origin, and request/response temporal scope all match. A rejected bound query
must suppress cached or embedded trust. Generic lineage exports remain
generic follow-on views and do not carry the selected profile context.

The route's pre-policy resolver is authorization context, not an emitter of
source-run facts. The lineage service independently resolves the requested run
through the run index and canonical decision-packet reader, then emits a run
relation only when the verified selected profile exactly matches the entry's
full ref. The route checks that service result against the bound resolver before
it returns the graph. Null/legacy refs can be returned as informational
graphs. A same-tenant but different run receives no source-run claim or trust
grade; a present ref/run mismatch may be refused by route reconciliation.

The dashboard shares one admission generation across batch and single-lineage
reads for the complete lineage/ref/run/origin/time identity. A pending or
rejected revalidation makes older cached graphs ineligible for trust in the
overview, quantity popover, and Inspector until a matching current read is
admitted. The Inspector's status and hash controls use the same subject. When
no selected-profile context exists, the Inspector labels the view as generic;
deep dive and export remain generic follow-on views even when the local
Inspector shows the exact profile tuple.

An unbound popover cannot promote a quantity's embedded source-run candidate
into a profile grade. It needs the overview's admitted profile context before
issuing a bound read; otherwise it remains informational. Dashboard request,
response, and cache identities preserve omitted temporal fields separately
from explicit `null`. Missing request or response scope withholds trust. Query
parameters encode null values as omission on the wire, so the dashboard admits
only when the returned scope structurally matches its retained request scope.

The batch response adds profile graph fields in addition to
`lineage_resolutions`. Strict prior response DTOs may reject those additions,
and the prior strict request model rejects `run_id` and
`selected_artifact_refs`. The candidate has no old-output or old-request mode,
so no compatibility window is claimed. Upgrade strict readers before the server
emits the new response fields, then use a coordinated client/server sequence
that does not send the new request shape to an older server. This change does
not provide a request feature gate or establish the supported external consumer
set. Hold promotion until both are addressed.

### 4. Use explicit artifact media negotiation

- default preview workflows should keep requesting JSON;
- raw artifact retrieval should use `GET /api/v1/artifacts/{artifact_id}/download`
  or request an explicit binary media type.

### 5. Honor cache validators

Immutable artifact resources may return `304 Not Modified` when clients present
matching validators. Client caches should preserve and replay:

- `ETag`
- `If-None-Match`
- `Last-Modified`
- `If-Modified-Since`

<!-- BEGIN POLICYOS GENERATED: human-decision-gate-client-migration -->
## Human-decision gate response compatibility

Clients reading `policyos.runtime.human_decision_gate.v1` must handle each response status and retain the tenant, provenance and resolution time.

| Response property | Value |
| --- | --- |
| Contract | policyos.runtime.human_decision_gate.v1 |
| Purpose | review_projection |
| Audience | ["reviewer","expert","machine"] |
| Tenant field | tenant_id |
| Values of `status` | ["invalid_source","artifact_missing","producer_missing","revalidation_required","blocked","available"] |
| Provenance fields | ["source_kind","source_ref","run_id","verifier_epoch"] |
| Resolution time field | resolved_at |
| Fixed value of `operational_authority` | false |

Reading the gate gives the reviewer a record of the decision. Submitting a decision requires a separate protected operation. Regenerate strict API clients when the response or a referenced component changes.

See the [Runs API reference](runs.md#human-decision-gate-response-contract) for the complete schema. The OpenAPI snapshot has SHA-256 `3fd366bcb613f45370d7a85277093e85abeae3d56b8f499597e00644cc43395b`. The response and its referenced components have SHA-256 `c02aae1ecaaf681822fe97b561228d8b848985b074bea6e9bc9683a501a8449e`.
<!-- END POLICYOS GENERATED: human-decision-gate-client-migration -->

## Capacity reports and reviewed programs

Migration owner: `team-runtime`, with `team-ops` for local state and
`team-ir` for stored artifacts.

Upgrade the server, runtime client and dashboard together. Old strict readers
can reject a new field. New readers can reject an old response with that
field missing. The API path version alone cannot establish compatibility.

1. Generate the clients from the selected OpenAPI snapshot. Exercise both
   `GET /api/v1/runs/{run_id}/paper` and
   `GET /api/v1/runs/{run_id}/case-inspection` with a capacity candidate.
   A capacity comparison requires `limits`. Its run paper case requires
   `measurement_basis`. Preserve the measured and assumed counts, how the
   inputs were assigned, and the unresolved source and equation checks.
   Never default a missing basis to zero measurements or verified data.
   For a comparison covering multiple populations, preserve the mapping in
   each period's `population_outcomes` and read `population_values` by
   population ID. Compare the IDs with the complete framing selection before
   showing group results. Neither the overall count nor the protected minimum
   identifies a district. An older aggregate-only record has no group breakdown.
   Test a removed population binding and a change to one group's threshold.
2. Supply `observed_inputs` only for selected historical cells. Keep those
   references separate from ordinary evidence. To check an assignment against
   a model, supply its exact `input_ports_ref`. Test a missing cell, a changed
   declaration and a withdrawn source before exposing a cached comparison.
3. Check strict consumers of the predictive calibration association against
   versions v8 and v9. Preserve blocked outcomes and the limitations of runs
   without a profile. Accept the optional `provider_result_digest` and
   `discovery_provider_result_digest` fields on capability results.
4. Resume a saved choice before and after delivery. Reopen the original question,
   review and selected program. If the saved scope or source changed, show the
   refusal and retain history. Do not submit a replacement automatically.
5. Read the optional `framing_revision_ref` on a human decision request as
   a reference to a particular view. Use the returned artifact ID, kind,
   media type and manifest profile with the selected frame and scope. If
   those inputs are incomplete, leave positions unavailable. Never infer a
   person's view from the current proposal or from a later revision.
6. The positions list omits `actor_ref`. Key an entry by its record reference
   and ordinal. Display the role and currentness without guessing the person's
   identity. Distinct entries do not establish the participant count. Original
   signed records and the author's receipt retain their separate access rules.
7. Use `GET /api/v1/evidence/context-candidates/{case_id}/policy-target`
   only for an explicitly configured local comparison. Deploy the matching
   action policy and regenerate both clients. The reviewer needs `RUNS_REVIEW`
   and the exact configured tenant, cell and user. Check the program, population,
   unit, observation window and per-world counts together. Retain
   `finite_candidate_comparison_only` and `event_equivalence=not_established`.
   Withhold the comparison on a missing grant or a failed read. Do not cache
   the response, dispatch it to a model or use an earlier arithmetic answer
   to fill a missing measurement. During recovery leave this view unavailable
   until the matching server, policy and clients are restored.

### Stored selections and model usage

Keep framing revisions v1 and v2 and capacity handoffs v1 and v2 under their original
rules. A population binding needs framing v3 and a matching v3 handoff.
Scale requests with population mappings and trajectories with population
values use v2. Do not add group fields to an older record. Recompute from a
newly selected frame and keep the original aggregate history accessible.

Context candidate v3 binds reported token usage to the selected attempt and
response. An empty answer can have measured usage and no displayable text.
Keep any unresolved reservation until independent reconciliation. Earlier
v1 and v2 records retain their own checks. Never infer a bill or a missing
measurement from the absence of a candidate.

For recovery, follow the [release runbook](../../runbooks/migration-release-promotion.md#capacity-and-program-recovery).

## Rollout Checklist

- verify bearer/JWT flows against the fail-closed `/auth/me` behavior;
- add route-specific `Idempotency-Key` to every natural-language launch caller
  and preserve it across same-intent retries; use `X-Idempotency-Key` only on
  middleware-supported routes that document it;

- replace one-by-one read loops with batch endpoints where possible;
- update generated client/OpenAPI review to include deprecation headers and
  cache validators;

- capture request IDs in client logs so support can correlate with audit trails.

## Validation Checklist

Run these before declaring a Runtime API client migration complete:

```bash
PYTHONPATH=src:. uv run --extra runtime --extra ml python tools/ops_runners/runtime/check_runtime_api_contract.py
uv run pytest -q tests/unit/runtime/http/test_runtime_api_authz.py \
  tests/unit/core/security/test_auth_middlewares.py \
  tests/unit/core/security/test_router.py
```

Client-facing behavior is also covered by:

- `tests/unit/runtime/http/test_runtime_api_write_path_hardening.py`
- `tests/unit/runtime/http/test_artifact_inspector_api.py`
- `tests/unit/runtime/http/test_runs_api.py`
- `tests/unit/runtime/http/test_api_maturity.py`

### Shared operation identity migration

`runtime_operation_intents` now uses typed scope as part of its primary key, so a route intent is distinct even when its candidate run id matches another route claim. The SQLite migration transaction rebuilds the table when the old primary key still includes `run_id`; PostgreSQL replaces that primary-key constraint in its migration transaction. Both preserve stored claim rows and values. Only recognized `run.predictive_calibration.v1` rows are backfilled from their stored `run_id`, and only recognized `control.nl_pre_admission.v1` rows receive the fixed `control.runs.nl` route scope. Unclassified rows, duplicate identities after rekeying, or malformed scopes abort migration rather than inventing identity. The R3 NL attempt handle continues to derive from owner purpose/route, authenticated tenant/cell/subject, and the hashed idempotency key; its actual candidate `run_id` remains separate provenance, and raw keys are not stored. The event-observation response adds the `no_call` literal for a producer-attested refusal before provider completion. Regenerate OpenAPI and generated clients after source freeze; no generated artifacts are hand-authored in this source proposal.

Catalog read-source exceptions now use the experimental
`data_forge.read_api.catalog.CatalogReadSourceError` subtype. Existing
`CatalogSelectionError` handlers remain valid. Code that relied on the private
raw open-change `ValueError` must handle this typed family instead; the exact
`catalog_read_source_changed_while_opening` code and old diagnostic detail are
retained. Runtime acquisition converts an actual source fault into its existing
`AcquisitionPlannerBindingError` with optional `source_refusal_code`; N7
persists the corresponding source-refusal diagnostic. This is a refusal
carrier, not admission, currentness, acquisition success or a new HTTP DTO.

Escaped native Catalog query errors, including a closed DuckDB backend, now
propagate as `CatalogReadSourceError` with
`catalog_read_native_query_unavailable` and the original driver cause. A caller
that handled raw driver exceptions should handle the typed owner family; no
empty-source observation is manufactured.
