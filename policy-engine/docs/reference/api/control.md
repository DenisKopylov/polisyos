# Control Plane API

Related explanation: [Security Model](../../explanation/security-model.md).

Freshness: 2026-10-14
Owner: `@runtime-owners`
Source of truth: `src/polisyos/runtime/http/routes/control.py`, the existing owners under `src/polisyos/runtime/http/services/control/` (public aggregation in `control/api.py` and lifecycle in `control/run_lifecycle.py`), `src/polisyos/runtime/http/services/control_plane_store.py`, `src/polisyos/runtime/http/mutation_policy.py`, `src/polisyos/runtime/http/execution_policy.py`, and `schemas/runtime_api_v1.openapi.json`
Source pin: `bafca83bff9ff49eef1466bc491a8420b5cd1dbb`
Validation status: The selected advisory-memory use and withdrawal scenarios, historical request compatibility cases, and API artifact generation passed. The broader command list below describes this page's standing validation scope.
Validation:

- `uv run pytest -q tests/unit/runtime/http/test_control_import_boundary.py tests/unit/runtime/http/test_control_api.py tests/unit/runtime/http/test_runtime_api_write_path_hardening.py tests/unit/runtime/http/test_control_hardening.py`
- `PYTHONPATH=src:. uv run --extra runtime --extra ml python tools/ops_runners/runtime/check_runtime_api_contract.py`

The control plane is the write-capable HTTP orchestration surface for launching
runs, driving data collection, and operating Lex and decision-validity
workflows. An accepted job or successful request records route/job state; by
itself it does not establish producer evidence admissibility, a complete causal
policy-design chain, or publication authority.

## Execution Model

`ControlPlaneService` bridges HTTP requests to scientist and fabric operations.

- Workflow launches return a `RunLaunchResponse` with `status`, `run_id`, `job_id`, and `effective_execution_profile`.
- Lex triggers return a similar accepted response with `pipeline_id` and `job_id`.
- Durable job state is read through `GET /api/v1/control/jobs/{job_id}`.
- When the resolved worker backend is `embedded`, `ControlWorker` leases jobs from the durable control store and renews heartbeats while processing them.
- Shutdown before handler admission abandons a pending claim. A stop observed
  inside the lease transaction rolls back the claim and its events. If the
  claim has already committed, the owner may expire its exact current attempt
  and record `control.job.dispatch_withdrawn`. Another worker can then reclaim
  it normally. If withdrawal is unavailable, the lease expires in the usual
  way. An admitted handler follows the existing drain and fence rules.
- The independent SQLite renewal peer reports ready after its first renewal
  commits. A renewal must match the current worker, execution attempt and
  unexpired lease. When readiness fails, inspect the durable job and lease
  before retrying work.
- `TaskRunner` is the lightweight in-process thread-pool executor intended for local/dev use. It is not the durable production path.

## Write-Path Controls

All `POST /api/v1/control/*` mutations pass through
`MutationProtectionMiddleware` before the route handler.

- Per-tenant write rate limits return `429 rate_limit_exceeded`.
- `X-Idempotency-Key` is the optional middleware replay key on routes that
  document that mechanism; replay is scoped by tenant, method, path, and request hash.
  Reusing it for changed payload returns `409 idempotency_key_reused`.
  A matching request returns `409 idempotency_request_in_progress` while
  its local reservation is active. If the shared replay directory holds an
  unresolved dispatch guard, a matching request returns
  `409 idempotency_request_unresolved`. Preserve the key and resolve the
  mutation through its route owner before retrying. A completed response can be
  replayed by another Runtime using the same directory.
- Observation lifecycle writes resolve the current actor against the installed
  owner for every request. The lifecycle binds each recheck, recurrence, and
  receipt to its exact plan and operation. Middleware rate limiting and audit
  apply, and the owner rechecks admission on completed retries.
- An ordinary snapshot launch through `POST /api/v1/control/runs` can use the
  route-owned `Idempotency-Key` described below. Requests using this header
  bypass the middleware completed-response cache.
- `POST /api/v1/control/runs/nl` bypasses the generic X-key response cache so a
  cached reply cannot precede validation by its route-owned attempt contract. The
  middleware still rate-limits and audits requests reaching its audit path; the
  supplied X-key and body hash remain auditable. Route-owner retries remain subject
  to the per-tenant write quota.
  Every execution profile requires `Idempotency-Key`; the server binds it to
  the verified actor, tenant, cell, route purpose, and normalized request intent
  before provider preflight or job admission. Recovery returns the exact shared
  owner binding and complete append-only history. Research/governed/production
  admission and complete-evidence terminal outcomes require a prior complete
  settlement. A pre-completion refusal can be resolved only by the typed
  producer-attested `no_call` observation and its exact typed
  `producer_no_call_reason` (`producer_run_binding_not_established` or
  `provider_preflight_not_started`), joined to the source-owned failure code in
  both append-only history and the aggregate response. An empty ledger read is
  unavailable, not proof of no call. Dev admission records a direct
  started-to-admitted transition with `not_applicable` producer evidence and does
  not claim a settlement event. Reuse a key only for the same intent.
  `X-Idempotency-Key` does not substitute for this required header.
- If provider preflight returns a rejected launch with a `job_id`, the linked
  job starts in `failed` at phase `provider_preflight`. Its initial progress
  includes the typed failure and the preflight report reference. The authorized
  job reader can recover these fields after restart. The failed state does not
  establish whether the provider was called. Use the linked attempt's producer
  observation for that decision.
- After an ambiguous reply, reuse the same key only with the same request and query
  `GET /api/v1/control/admission-attempts/by-idempotency-key`. An initiating
  Analyst or Admin may also read the same attempt by ID. The read uses the
  original subject, tenant, cell and verified issuer. A fresh token for the
  same identity works. Earlier attempts require issuer evidence from the
  linked job's reconciled creation event and permission provenance from its
  verified queue payload. Recovery preserves the original source of launch
  authority, including a deployment grant. Missing evidence leaves a historical
  attempt unresolved for a signed user. A no-store `404` leaves the
  attempt and any provider work unresolved. The dashboard retains the same
  key when a terminal status has an unavailable producer observation, and clears
  it only after the owner binding, caller scope, complete status history, and
  profile-specific producer basis agree. A missing or mismatched producer-call
  state/reason pair keeps the key unresolved. Malformed or missing persisted evidence
  fails closed and is never interpreted as an empty observation.
- The existing key slot remains tied to route, tenant, cell and subject. A
  second issuer with the same subject cannot claim that slot or recover its
  attempt. An independent intent uses a fresh key. A service launch can
  replay its own accepted intent. It cannot replay an intent submitted under
  human launch authority.
- For a keyed 4xx, Runtime sends the no-attempt marker only when no committed
  claim exists in the slot at the time of the read. Another in-flight send can
  still claim the slot. A browser retains a key that has been used for a
  prior or overlapping send even when one response reports no attempt.
- Before enabling issuer-bound writes, update all processes serving NL launch
  or admission recovery to a release that reads legacy v1 intent records
  and v2 intent records bound to issuer and recovery audience. Keep that
  reader in place when rolling back other runtime components.
- Concurrent reuse while the first request is still pending returns
  `409 idempotency_request_in_progress`.

- Mutation audit entries are appended to
  `.polisyos/runtime/audit/mutations.jsonl`.

- Control-store and CAS dependency guards return typed `503`/`504` problem
  responses instead of hanging worker threads silently.

Validation anchors:

- `tests/unit/runtime/http/test_runtime_api_write_path_hardening.py`
- `tests/unit/runtime/http/test_control_hardening.py`
- `tests/unit/runtime/http/test_control_plane_store.py`
- `tests/unit/runtime/http/test_control_service_di.py`
- `tests/unit/runtime/http/test_runtime_api_observability.py`

## Observation lifecycle

Install an observation lifecycle owner for the selected tenant, cell, audience,
and recipients. Use `GET /api/v1/control/observation-lifecycle/{plan_id}` for
current state or add `?revision=<number>` to read a historical edition. The GET
uses `Cache-Control: no-store`.

Submit a dated snapshot, watch cadence change, or closure to
`POST /api/v1/control/observation-lifecycle/{plan_id}/revisions`. Submit one
recheck of an admitted source to `POST .../{plan_id}/rechecks`. Use
`POST .../{plan_id}/advance` to settle existing receipts and process due work on
the owner clock. A pending operation retains its reservation. Exhausting paid
work leaves the reserve and receipts for current signature obligations
available. Each returned selected CAS reference identifies the corresponding
edition, source progress, or accounting evidence.

## Selected policy revision

On an authenticated development Runtime with tenant and cell artifact scoping
enforced, set `POLISYOS_POLICY_REVISION_PROFILE_FILE` to the selected enrollment
JSON and `POLISYOS_POLICY_REVISION_SQLITE_PATH` to its durable edition index.
The enrollment binds the run, tenant, cell, case, editable variant, exact
baseline manifest, trust profile, and current readers and editors. Every
editor must also be a reader. An incomplete or invalid configuration fails
startup.

- `GET /api/v1/control/policy-revisions/{run_id}` opens the current candidate
  edition. Use `?revision=<number>` to reopen a prior edition.
- `POST /api/v1/control/policy-revisions/{run_id}/preview` compares an edit
  against the selected current edition and returns a preview bound to the
  authenticated editor.
- `POST /api/v1/control/policy-revisions/{run_id}/confirm` consumes that exact
  preview. A label change records a cosmetic revision without a recalculation.
  A change to the selected wait threshold recalculates through the current
  policy comparison owner. Repeating a confirmed preview returns the existing
  edition after admission. An outdated or foreign preview is refused.

Each operation rechecks the actor and run binding. These responses use
`Cache-Control: no-store` and carry candidate revision state.

## Endpoint Summary

These tables summarize the operations discussed here; they are not a complete
route census. Use the committed OpenAPI snapshot for schema-described
operations and `src/polisyos/runtime/http/routes/control.py` for runtime route
behavior.

### Run Launch And Feedback

| Method | Path                                                    | Request body                | Response body                        |
| ------ | ------------------------------------------------------- | --------------------------- | ------------------------------------ |
| `POST` | `/api/v1/control/runs`                                  | `WorkflowRunRequest`        | `RunLaunchResponse`                  |
| `POST` | `/api/v1/control/runs/nl`                               | `NaturalLanguageRunRequest` | `RunLaunchResponse`                  |
| `POST` | `/api/v1/control/runs/{run_id}/feedback/evaluate`       | None                        | `FeedbackActionResponse`             |
| `POST` | `/api/v1/control/runs/{run_id}/reissue`                 | None                        | `FeedbackActionResponse`             |
| `GET`  | `/api/v1/control/jobs/{job_id}`                         | None                        | `ControlJobResponse`                 |
| `GET`  | `/api/v1/control/admission-attempts/{attempt_id}`       | None                        | `ControlPreAdmissionAttemptResponse` |
| `GET`  | `/api/v1/control/admission-attempts/by-idempotency-key` | Idempotency-Key header      | `ControlPreAdmissionAttemptResponse` |

### Data Discovery, Resolution, And Ingestion

| Method | Path                                                    | Request body               | Response body                 |
| ------ | ------------------------------------------------------- | -------------------------- | ----------------------------- |
| `POST` | `/api/v1/control/data/discover`                         | `DataDiscoverRequest`      | `DataDiscoverResponse`        |
| `POST` | `/api/v1/control/data/resolve`                          | `DataResolveRequest`       | `DataResolveResponse`         |
| `POST` | `/api/v1/control/data/preview`                          | `DataPreviewRequest`       | `DataPreviewResponse`         |
| `POST` | `/api/v1/control/data/ingest`                           | `IngestRequest`            | `IngestResponse`              |
| `GET`  | `/api/v1/control/data/catalog/search`                   | None                       | `DataCatalogSearchResponse`   |
| `GET`  | `/api/v1/control/data/index/stats`                      | None                       | `IndexStatsResponse`          |
| `GET`  | `/api/v1/control/data/promotion/candidates`             | None                       | `PromotionCandidatesResponse` |
| `POST` | `/api/v1/control/data/promotion/{promotion_id}/approve` | `PromotionDecisionRequest` | `PromotionDecisionResponse`   |
| `POST` | `/api/v1/control/data/promotion/{promotion_id}/reject`  | `PromotionDecisionRequest` | `PromotionDecisionResponse`   |
| `GET`  | `/api/v1/control/data/connectors`                       | None                       | `ConnectorsListResponse`      |
| `GET`  | `/api/v1/control/data/cache`                            | None                       | `CacheStatusResponse`         |
| `GET`  | `/api/v1/control/data/profiles`                         | None                       | `SourceProfilesListResponse`  |
| `GET`  | `/api/v1/control/data/binding-profiles`                 | None                       | `BindingProfilesListResponse` |
| `GET`  | `/api/v1/control/capabilities`                          | None                       | `CapabilityManifestResponse`  |
| `GET`  | `/api/v1/control/llm/profiles`                          | None                       | `ModelProfilesListResponse`   |

### Lex Operations

| Method | Path                                       | Request body        | Response body               |
| ------ | ------------------------------------------ | ------------------- | --------------------------- |
| `POST` | `/api/v1/control/lex/trigger`              | `LexTriggerRequest` | `LexTriggerResponse`        |
| `GET`  | `/api/v1/control/lex/status/{pipeline_id}` | None                | `LexPipelineStatusResponse` |
| `GET`  | `/api/v1/control/lex/graph/stats`          | None                | `LexGraphStatsResponse`     |
| `GET`  | `/api/v1/control/lex/search-profile`       | None                | `LexSearchProfileResponse`  |
| `POST` | `/api/v1/control/lex/search`               | `LexSearchRequest`  | `LexSearchResponse`         |

### Operational Endpoints

| Method | Path                                                                       | Request body                   | Response body                     |
| ------ | -------------------------------------------------------------------------- | ------------------------------ | --------------------------------- |
| `GET`  | `/api/v1/control/workers`                                                  | None                           | `ControlWorkersResponse`          |
| `GET`  | `/api/v1/control/outbox`                                                   | None                           | `ControlOutboxEventsResponse`     |
| `POST` | `/api/v1/control/decision-validity/events`                                 | `DecisionValidityEventRequest` | `DecisionValidityEventResponse`   |
| `GET`  | `/api/v1/control/runs/{run_id}/decision-validity`                          | None                           | `DecisionValiditySummaryResponse` |
| `GET`  | `/api/v1/control/decision-packets/{decision_packet_ref}/decision-validity` | None                           | `DecisionValiditySummaryResponse` |

Committed OpenAPI endpoints share the common response codes `200`, `400`,
`401`, `403`, `404`, `422`, and `500`. Hardened write paths may additionally
return `409`, `429`, `503`, or `504` depending on idempotency, rate-limit, and
dependency state.

## Workflow Runs

### `POST /api/v1/control/runs`

Launch a workflow run using bound input artifacts or a data view request.

For an ordinary workflow backed by one data snapshot, choose an optional
`Idempotency-Key` before the first submission. After an ambiguous response,
reuse the same key with the same request body and query under the same verified
actor, tenant, and cell. Runtime binds the key to the authorized body, query, and
selected resource. A completed intent returns the original launch receipt
with `X-Idempotent-Replay: true`. A changed intent or a still-unresolved
submission returns HTTP 409. A request with duplicate `Idempotency-Key` headers,
or both `Idempotency-Key` and `X-Idempotency-Key`, returns HTTP 422.

- Request body: `WorkflowRunRequest`
  - Required: `data_source`
  - Useful optional refs: `trinity_bundle_ref`, `policy_spec_ref`, `model_spec_ref`, `research_intent_ref`, `knowledge_bundle_ref`, `norm_pack_ref`, `calibration_report_ref`
  - Optional execution controls: `execution_profile`, `checkpoint_policy`, `params`, `policy_flags`
- Response body: `RunLaunchResponse`
  - `status`
  - `run_id`
  - `job_id`
  - `effective_execution_profile`
  - `message`
- Special error:
  - `400 missing_data_source` when no `data_snapshot_ref`, `input_bindings_ref`, or `data_view_request_ref` is supplied

```bash
curl -X POST "http://localhost:8000/api/v1/control/runs" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "data_source": {
      "data_snapshot_ref": "sha256:1111111111111111111111111111111111111111111111111111111111111111"
    },
    "execution_profile": "research"
  }'
```

```bash
http POST :8000/api/v1/control/runs \
  "Authorization:Bearer $TOKEN" \
  data_source:='{"data_snapshot_ref":"sha256:1111111111111111111111111111111111111111111111111111111111111111"}' \
  execution_profile=research
```

### `POST /api/v1/control/runs/nl`

Launch an agent-circuit run from a natural-language request.

- Required header: `Idempotency-Key`; generate one stable key per immutable
  request intent and reuse it only for an exact-intent retry. Set
  `IDEMPOTENCY_KEY` to that opaque key in the examples below.
- Request body: `NaturalLanguageRunRequest`
  - Required: `request`
  - Optional: `context`, `data_source`, `domain_hint`, `execution_profile`, `expected_outputs`, `governance_constraints`, `llm_model`, `llm_models`, `max_iterations`
  - Optional per-run advisory opt-in: `memory_use_intent: "advisory_run_memory.v1"`
- Response body: `RunLaunchResponse`

An authorized user can opt in for one run. Runtime binds the opt-in to the
authenticated request and looks up applicable memory in the tenant and cell's
configured profile. The advisory can shape the first uncached N4 draft in an
initial Generic generation. Omission, `null`, or the absence of a current
eligible lesson leaves the draft input unchanged.

When `data_source.data_snapshot_ref` selects a retained MeasurementRoot
snapshot, Runtime binds that exact reference to the admitted job. The N7
candidate reader reconciles the selected producer event and captured Catalog
receipt, checks paging and row counts, and reads the retained rows. The read
makes zero new supplier calls and retains the candidate input's recorded scope.

The run timeline at `GET /api/v1/runs/{run_id}/timeline` records
`ADVISORY_MEMORY_PRE_USE_COMMITTED` when Runtime admits the advisory for use.
The event links the exact selected request, source lesson, and advisory
influence artifact. The influence artifact carries the prepared-input digest
and remains in the run's tenant and cell scope. Its authority is limited to
advisory input for that draft.

```bash
curl -X POST "http://localhost:8000/api/v1/control/runs/nl" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: $IDEMPOTENCY_KEY" \
  -d '{
    "request": "Estimate the welfare effect of a temporary wage subsidy for urban households.",
    "data_source": {
      "data_snapshot_ref": "sha256:1111111111111111111111111111111111111111111111111111111111111111"
    },
    "execution_profile": "research",
    "max_iterations": 6
  }'
```

```bash
http POST :8000/api/v1/control/runs/nl \
  "Authorization:Bearer $TOKEN" \
  "Idempotency-Key:$IDEMPOTENCY_KEY" \
  request="Estimate the welfare effect of a temporary wage subsidy for urban households." \
  data_source:='{"data_snapshot_ref":"sha256:1111111111111111111111111111111111111111111111111111111111111111"}' \
  execution_profile=research \
  max_iterations:=6
```

### `POST /api/v1/control/runs/{run_id}/feedback/evaluate`

Run post-deployment monitoring evaluation for an existing run.

- Request body: none
- Response body: `FeedbackActionResponse`
  - `action`
  - `status`
  - optional `monitoring_report_ref`
  - optional `compare_report_ref`
  - optional `reissue_plan_ref`

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/runs/$RUN_ID/feedback/evaluate"
```

```bash
http POST :8000/api/v1/control/runs/$RUN_ID/feedback/evaluate \
  "Authorization:Bearer $TOKEN"
```

### `POST /api/v1/control/runs/{run_id}/reissue`

Queue a human-gated reissue run using the run's reissue plan.

- Request body: none
- Response body: `FeedbackActionResponse`
  - `action="reissue"`
  - `status="accepted"`
  - optional `reissued_run_id`
  - optional monitoring/compare/reissue plan refs

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/runs/$RUN_ID/reissue"
```

```bash
http POST :8000/api/v1/control/runs/$RUN_ID/reissue \
  "Authorization:Bearer $TOKEN"
```

### `GET /api/v1/control/jobs/{job_id}`

Poll durable background job state.

- Response body: `ControlJobResponse`
  - `job_id`
  - `kind`: `workflow_run`, `natural_language_run`, or `lex_pipeline`
  - `state`: `pending`, `running`, `completed`, or `failed`
  - `run_id` or `pipeline_id` where applicable
  - `progress`
  - `submitted_at`, `started_at`, `finished_at`

For completed `natural_language_run` jobs that consume a persisted N4 source,
`progress.generation_source_read_provenance` reports the selected source read's
`canon_read_status`, selected artifact/profile identity, and the separate
`reader_materialized` / `producer_attestation_status: not_established` facts.
Its `read_trace` retains each nested GenerationSourceRepository JSON read used
by that served operation, including its own selected identity and status.
`profile_absent_unqualified_candidate` is available only through an explicit
candidate-only compatibility read; current and unknown selections refuse absence by
default, and no historical eligibility is inferred. It does not imply producer
attestation, currentness, or authority. The
status is copied from the exact generation-source read used by the job and is
paired with `candidate_proposal_ref`, rather than recomputed by a preview.

An authenticated `RUNS_VIEW` reader in the job's tenant and cell can receive an
optional normative applicability publication under `progress`.

- `candidate_normative_applicability_publication.status` is `published` after
  Runtime verifies the exact completion pointer and replays the scoped
  projection. The response includes `candidate_normative_applicability_projection`
  and `candidate_normative_applicability_projection_artifact_ref`.
- A verified job scope with an unreadable or changed selected artifact returns
  publication `status: unavailable` and a `reason_code`. The projection and
  its artifact reference are omitted.
- An absent pointer or unmatched reader scope omits the optional fields.

The projection is `candidate_only`. Its `source_binding_status` reports the
verified source separately from legal applicability and currentness, which
remain `not_established`. `retrieval_status: missing_store` indicates that no
Lex store was available for the candidate query. P20 normative disposition
has its own evidence and remains separate from this readback.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/jobs/$JOB_ID"
```

```bash
http GET :8000/api/v1/control/jobs/$JOB_ID \
  "Authorization:Bearer $TOKEN"
```

## Data Discovery And Ingestion

### `POST /api/v1/control/data/discover`

Run bounded ExploreLane discovery over connector metadata.

- Request body: `DataDiscoverRequest`
  - Required: `data_needs`
  - Optional budgets: `cost_budget_usd`, `time_budget_ms`
  - Optional fan-out limits: `max_candidates_total`, `max_discovery_calls_per_source`, `max_sources_per_query`
- Response body: `DataDiscoverResponse`
  - `candidates`
  - `docs_fetched_total`
  - `index_stats`
  - `warnings`

```bash
curl -X POST "http://localhost:8000/api/v1/control/data/discover" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "data_needs": [
      {
        "metric": "unemployment_rate",
        "granularity": "monthly",
        "purpose": "policy_baseline"
      }
    ],
    "max_candidates_total": 10,
    "time_budget_ms": 5000
  }'
```

```bash
http POST :8000/api/v1/control/data/discover \
  "Authorization:Bearer $TOKEN" \
  data_needs:='[{"metric":"unemployment_rate","granularity":"monthly","purpose":"policy_baseline"}]' \
  max_candidates_total:=10 \
  time_budget_ms:=5000
```

### `POST /api/v1/control/data/resolve`

Resolve `DataNeed[]` into concrete `FetchPlan[]`.

- Request body: `DataResolveRequest`
  - Required: `data_needs`
  - Optional: `mode` (`fastlane`, `explorelane`, `hybrid`), `allow_explore_fallback`
- Response body: `DataResolveResponse`
  - `mode`
  - `candidates`
  - `fetch_plans`
  - `warnings`

```bash
curl -X POST "http://localhost:8000/api/v1/control/data/resolve" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "hybrid",
    "allow_explore_fallback": true,
    "data_needs": [
      {
        "metric": "unemployment_rate",
        "granularity": "monthly"
      }
    ]
  }'
```

```bash
http POST :8000/api/v1/control/data/resolve \
  "Authorization:Bearer $TOKEN" \
  mode=hybrid \
  allow_explore_fallback:=true \
  data_needs:='[{"metric":"unemployment_rate","granularity":"monthly"}]'
```

### `POST /api/v1/control/data/preview`

Preview a single fetch plan through the quality gate.

- Request body: `DataPreviewRequest`
  - Required: `fetch_plan`
  - Optional: `allow_fallback`
- Response body: `DataPreviewResponse`
  - `preview`: `FetchPreview`

```bash
curl -X POST "http://localhost:8000/api/v1/control/data/preview" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "allow_fallback": true,
    "fetch_plan": {
      "plan_id": "plan-unemployment-monthly",
      "metric_id": "unemployment_rate",
      "connector_id": "world_bank",
      "dataset_id": "SL.UEM.TOTL.ZS",
      "max_preview_rows": 50
    }
  }'
```

```bash
http POST :8000/api/v1/control/data/preview \
  "Authorization:Bearer $TOKEN" \
  allow_fallback:=true \
  fetch_plan:='{"plan_id":"plan-unemployment-monthly","metric_id":"unemployment_rate","connector_id":"world_bank","dataset_id":"SL.UEM.TOTL.ZS","max_preview_rows":50}'
```

### `POST /api/v1/control/data/ingest`

Execute connector ingestion and optionally emit a data snapshot and input bindings.

- Request body: `IngestRequest`
  - Optional connector batch: `datasets[]`
  - Optional resolved plans: `fetch_plans[]`
  - Optional controls: `execution_mode`, `cache_policy`, `binding_profile_id`, `produce_data_snapshot`, `produce_input_bindings`
- Response body: `IngestResponse`
  - `status`
  - `message`
  - optional `data_snapshot_ref`
  - optional `input_bindings_ref`
  - optional `evidence_bundle_ref`
  - optional `warnings[]`

```bash
curl -X POST "http://localhost:8000/api/v1/control/data/ingest" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "source": "world_bank",
    "datasets": [
      {
        "connector_id": "world_bank",
        "dataset_id": "SL.UEM.TOTL.ZS"
      }
    ],
    "produce_data_snapshot": true,
    "produce_input_bindings": true
  }'
```

```bash
http POST :8000/api/v1/control/data/ingest \
  "Authorization:Bearer $TOKEN" \
  source=world_bank \
  datasets:='[{"connector_id":"world_bank","dataset_id":"SL.UEM.TOTL.ZS"}]' \
  produce_data_snapshot:=true \
  produce_input_bindings:=true
```

## Catalog, Promotion, And Capability Surfaces

### Search And Inspection Endpoints

| Method | Path                                    | Key query parameters              | Response body                 |
| ------ | --------------------------------------- | --------------------------------- | ----------------------------- |
| `GET`  | `/api/v1/control/data/catalog/search`   | `metric` required, `geo`, `limit` | `DataCatalogSearchResponse`   |
| `GET`  | `/api/v1/control/data/index/stats`      | None                              | `IndexStatsResponse`          |
| `GET`  | `/api/v1/control/data/connectors`       | None                              | `ConnectorsListResponse`      |
| `GET`  | `/api/v1/control/data/cache`            | None                              | `CacheStatusResponse`         |
| `GET`  | `/api/v1/control/data/profiles`         | None                              | `SourceProfilesListResponse`  |
| `GET`  | `/api/v1/control/data/binding-profiles` | None                              | `BindingProfilesListResponse` |
| `GET`  | `/api/v1/control/capabilities`          | None                              | `CapabilityManifestResponse`  |
| `GET`  | `/api/v1/control/llm/profiles`          | None                              | `ModelProfilesListResponse`   |

Composer bootstrap reads both capabilities and model profiles with `runs.launch`
in the active tenant collection. Creating a framing revision also requires
`runs.launch`. Reading a stored revision requires `runs.view` and the exact
framing scope of the caller.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/data/catalog/search?metric=unemployment_rate&geo=UA&limit=10"

curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/data/index/stats"

curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/data/connectors"

curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/data/cache"

curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/data/profiles"

curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/data/binding-profiles"

curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/capabilities"

curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/llm/profiles"
```

```bash
http GET :8000/api/v1/control/data/catalog/search \
  "Authorization:Bearer $TOKEN" \
  metric==unemployment_rate geo==UA limit==10

http GET :8000/api/v1/control/data/index/stats "Authorization:Bearer $TOKEN"
http GET :8000/api/v1/control/data/connectors "Authorization:Bearer $TOKEN"
http GET :8000/api/v1/control/data/cache "Authorization:Bearer $TOKEN"
http GET :8000/api/v1/control/data/profiles "Authorization:Bearer $TOKEN"
http GET :8000/api/v1/control/data/binding-profiles "Authorization:Bearer $TOKEN"
http GET :8000/api/v1/control/capabilities "Authorization:Bearer $TOKEN"
http GET :8000/api/v1/control/llm/profiles "Authorization:Bearer $TOKEN"
```

### Promotion Endpoints

| Method | Path                                                    | Request body               | Response body                 |
| ------ | ------------------------------------------------------- | -------------------------- | ----------------------------- |
| `GET`  | `/api/v1/control/data/promotion/candidates`             | None                       | `PromotionCandidatesResponse` |
| `POST` | `/api/v1/control/data/promotion/{promotion_id}/approve` | `PromotionDecisionRequest` | `PromotionDecisionResponse`   |
| `POST` | `/api/v1/control/data/promotion/{promotion_id}/reject`  | `PromotionDecisionRequest` | `PromotionDecisionResponse`   |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/data/promotion/candidates"

curl -X POST "http://localhost:8000/api/v1/control/data/promotion/$PROMOTION_ID/approve" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"reason":"Validated by data governance review."}'

curl -X POST "http://localhost:8000/api/v1/control/data/promotion/$PROMOTION_ID/reject" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"reason":"Coverage below required threshold."}'
```

```bash
http GET :8000/api/v1/control/data/promotion/candidates \
  "Authorization:Bearer $TOKEN"

http POST :8000/api/v1/control/data/promotion/$PROMOTION_ID/approve \
  "Authorization:Bearer $TOKEN" \
  reason="Validated by data governance review."

http POST :8000/api/v1/control/data/promotion/$PROMOTION_ID/reject \
  "Authorization:Bearer $TOKEN" \
  reason="Coverage below required threshold."
```

## Lex Control Endpoints

### `POST /api/v1/control/lex/trigger`

Start a Lex batch pipeline and return a durable job handle.

- Request body: `LexTriggerRequest`
  - Required: `cards_path`, `texts_path`, `output_dir`
  - Optional: `execution_profile`, `llm_model`, `resume`, `stages`, `status_filter`, `policy_flags`
- Response body: `LexTriggerResponse`
  - `pipeline_id`
  - `job_id`
  - `status`
  - `effective_execution_profile`

```bash
curl -X POST "http://localhost:8000/api/v1/control/lex/trigger" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "cards_path": "data/lex/cards",
    "texts_path": "data/lex/texts",
    "output_dir": "var/lex/pipeline-2026-04-03",
    "resume": true
  }'
```

```bash
http POST :8000/api/v1/control/lex/trigger \
  "Authorization:Bearer $TOKEN" \
  cards_path=data/lex/cards \
  texts_path=data/lex/texts \
  output_dir=var/lex/pipeline-2026-04-03 \
  resume:=true
```

### `GET /api/v1/control/lex/status/{pipeline_id}`

Poll Lex pipeline execution state.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/lex/status/$PIPELINE_ID"
```

```bash
http GET :8000/api/v1/control/lex/status/$PIPELINE_ID \
  "Authorization:Bearer $TOKEN"
```

### `GET /api/v1/control/lex/graph/stats`

Inspect Lex knowledge graph statistics for a given output directory.

- Query parameters:
  - `output_dir`: required filesystem path to the Lex graph/index output

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/lex/graph/stats?output_dir=var/lex/pipeline-2026-04-03"
```

```bash
http GET :8000/api/v1/control/lex/graph/stats \
  "Authorization:Bearer $TOKEN" \
  output_dir==var/lex/pipeline-2026-04-03
```

### `GET /api/v1/control/lex/search-profile`

Read the selected persisted Legal fact-generation snapshot for `output_dir` using
the same authorization scope as Lex search. An `available` response contains
`query_generation_intent`; a `refused` response contains a typed `refusal_code`.
Availability verifies the selected generation and inventory bytes. It does not
establish encoder currentness, graph membership, or institutional authority.
Search revalidates its actual inputs when it consumes this snapshot.

The dashboard reads this snapshot for the clicked output directory and retains
the exact intent for that search request. If the snapshot cannot be read, it
omits the intent and displays the resulting text fallback.

### `POST /api/v1/control/lex/search`

Search indexed Lex facts.

- Request body: `LexSearchRequest`
  - Required: `query`, `output_dir`
  - Optional: `top_k`, `query_generation_intent`
- Response always includes `search_mode` and nullable `vector_refusal_code`.
  Missing or incompatible vector intent produces text fallback with a named
  refusal. A selected generation can be available while executable runtime
  material is not established; `query_encoder_runtime_material_not_established`
  keeps the real text results and explains why vector encoding did not run. An
  empty result still carries these query-level diagnostics. The owner rechecks
  live named parameters/buffers, module mode/configuration, tokenizer state, and
  effective installed runtime before and after every encode lease. The bounded
  candidate assumes a trusted process with no concurrent external model/runtime
  mutation during a lease or callable-global/closure mutation while the profile
  is admitted. Its handle lock serializes owner leases but does not make checks
  atomic against mutation and restoration; untrusted in-process plugins are out
  of scope. Strict tensor identity
  accepts only CPU dense contiguous Torch tensors and C-contiguous NumPy arrays.
  Direct Scientist entity/fact/provision vector methods raise their typed refusal. The
  policy-verified candidate producer retains the actual hybrid-fallback and
  direct-route outcomes in each schema 1.1 candidate pack; schema 1.0 packs
  remain readable with status `not_recorded`.

```bash
curl -X POST "http://localhost:8000/api/v1/control/lex/search" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "query": "державна допомога домогосподарствам",
    "output_dir": "var/lex/pipeline-2026-04-03",
    "top_k": 10
  }'
```

```bash
http POST :8000/api/v1/control/lex/search \
  "Authorization:Bearer $TOKEN" \
  query="державна допомога домогосподарствам" \
  output_dir=var/lex/pipeline-2026-04-03 \
  top_k:=10
```

## Operational Endpoints

### `GET /api/v1/control/workers`

List current or recent control worker leases.

- Query parameters:
  - `active_only`: default `true`
- Response body: `ControlWorkersResponse`
  - `active_only`
  - `workers[]` with `worker_id`, `state`, `backend`, `active_job_id`, heartbeat and lease timestamps

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/workers?active_only=true"
```

### `GET /api/v1/control/outbox`

Inspect durable outbox events emitted by the control plane.

- Query parameters:
  - `state`: default `pending`
  - `limit`: default `100`, max `500`
- Response body: `ControlOutboxEventsResponse`
  - `state`
  - `limit`
  - `events[]` with topic, event key, job/run ids, payload, publish state, and error message

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/outbox?state=pending&limit=50"
```

### `POST /api/v1/control/decision-validity/events`

Publish a durable decision-validity event.

- Request body: `DecisionValidityEventRequest`
  - Required: `trigger_type`, `status`, `reason`
  - Optional: `dependency_keys`, `source_ref`, `dedupe_key`, `occurred_at`, `payload`
- Response body: `DecisionValidityEventResponse`
  - `event_id`
  - `dedupe_key`
  - `affected_packets`
  - `affected_statuses`
  - `message`

For a completed HTE source, Runtime restores the tenant and cell from the
completed job's persisted creation event and its matching outbox row. The
source delivery stays pending if that scope cannot be established. Scientist
records the ordered set of affected packets before updating them and verifies
each durable outcome. Runtime then enqueues the notification and acknowledges
the source delivery. A retry uses the same set and its original outcomes.

```bash
curl -X POST "http://localhost:8000/api/v1/control/decision-validity/events" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "trigger_type": "law_change",
    "status": "warning",
    "reason": "Tax code amendment changes eligibility thresholds.",
    "dependency_keys": ["norm_pack:ua-tax-code-2026-04"],
    "source_ref": "sha256:2222222222222222222222222222222222222222222222222222222222222222"
  }'
```

### `GET /api/v1/control/runs/{run_id}/decision-validity`

Read the full decision-validity lifecycle for a run's decision packet.

- Response body: `DecisionValiditySummaryResponse`
  - `decision_packet_ref`
  - `status`
  - `checked_at`
  - `reasons`
  - `triggers`
  - `review_required`
  - `recommended_action`
  - `lifecycle`
- Special error:
  - `404 decision_packet_missing` when the run has no decision packet

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/runs/$RUN_ID/decision-validity"
```

### `GET /api/v1/control/decision-packets/{decision_packet_ref}/decision-validity`

Read the same decision-validity summary directly by decision-packet artifact reference.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/decision-packets/$DECISION_PACKET_REF/decision-validity"
```
