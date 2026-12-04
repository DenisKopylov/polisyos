# Use the Control Plane

Related reference: [Control Plane API](../reference/api/control.md). Related how-to: [Deploy Runtime](deploy-runtime.md).

> This page is for operators and integrators who need to launch runs, ingestion,
> and Lex jobs through the runtime HTTP surface and understand control-plane
> state.

Owner: `@runtime-owners`
Source of truth: `src/polisyos/runtime/http/routes/control.py`, the control-plane service bindings, and `docs/reference/api/control.md`.
Repository source reviewed: `bafca83bff9ff49eef1466bc491a8420b5cd1dbb` on 2026-10-14; route-source inspection only. No control-plane request or runtime service was exercised in this update.

## Inputs

- a running Runtime API;
- a bearer token, if the auth path is enabled;
- `data_snapshot_ref`, `input_bindings_ref`, or `data_view_request_ref`;
- for a full workflow launch, `trinity_bundle_ref` and related references when
  needed.

## Outputs

- a `job_id` for durable polling;
- a `run_id` for run-facing debug APIs;
- access to the workers/outbox/data/Lex control surface.

## Commands

```bash
uvicorn 'polisyos.runtime.http.app:create_runtime_api_app' --factory --reload
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/control/jobs/$JOB_ID"
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/control/workers"
```

The PolicyOS control plane handles write-capable operations:

- launching a workflow run;
- launching a natural-language run;
- data discovery/resolve/ingest;
- Lex batch jobs;
- operational visibility through jobs, workers, outbox, and decision-validity
  endpoints.

## Before you begin

Confirm that the runtime is running:

```bash
uvicorn 'polisyos.runtime.http.app:create_runtime_api_app' --factory --reload
```

Also make a deliberate choice of execution profile and state store:

- `POLISYOS_EXECUTION_PROFILE`
- `POLISYOS_CONTROL_WORKER_BACKEND`
- `POLISYOS_CONTROL_STATE_STORE_BACKEND`
- `POLISYOS_CONTROL_SQLITE_PATH` or `POLISYOS_CONTROL_POSTGRES_DSN`

For more about the environment surface, see [Deploy Runtime](deploy-runtime.md).

## 1. Launch a workflow run

Basic launch:

The hash below is an illustrative placeholder, not an available input artifact.
A successful launch requires a persisted, authorized artifact whose content
matches the supplied `data_snapshot_ref`.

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

The response provides:

- `run_id`
- `job_id`
- `effective_execution_profile`

Use `run_id` for run-facing debug APIs and `job_id` for durable control-job
state.

Natural-language launches use `POST /api/v1/control/runs/nl` and require an
`Idempotency-Key`. A request may pass a retained `data_source.data_snapshot_ref`.
Runtime validates the stored `DataSnapshot`; only a snapshot whose typed
`source_lineage` is `MeasurementRootDataSnapshotLineage` selects the retained
measurement-root path. That path binds the exact snapshot to the admitted job,
then verifies the selected stored measurement-root payload and fetch receipt,
source selection and row completeness against the current Catalog/profile
before using its retained rows. It does not substitute another snapshot or
refetch the external source. Missing, mismatched or incomplete source evidence
is refused once this lineage selects the path; other snapshot lineages do not
select it. When the selected compiler requirement declares an observation unit or
period basis, Runtime checks those coordinates against the returned rows and
the connector schema. A known mismatch refuses the selected binding. Missing
source unit evidence remains an explicit candidate limitation. The check
establishes candidate observation scope and retained custody. Use in a model
still requires its own unit, period, and representation bindings.

An NL request may also set `memory_use_intent` to
`"advisory_run_memory.v1"` as an explicit opt-in. The route requires an
authenticated user with `runs.launch`; Runtime selects any applicable memory
from its scoped current registry and binds it to the authorized request. It can
inform an eligible initial N4 draft only after the source and profile checks
pass. Omission or `null` requests no memory. Applied guidance is advisory, not
current claim evidence or decision authority.

## 2. Poll durable job state

Check the job immediately after launch rather than infer its state from logs:

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/jobs/$JOB_ID"
```

Use the exact job ID returned by launch. Runtime checks the job's creation
record against the authenticated tenant and cell. An Analyst with `runs.view`
can read a job bound to their verified identity provider and subject.
An Admin or a deployment principal with an explicit `runs.view` grant can
read a job owned by their tenant and cell. Unknown IDs and jobs outside the
reader's scope return 404. Jobs with established tenant and cell ownership
and no verified creator issuer remain readable to those Admin or deployment
readers.

Focus on:

- `state`: `pending`, `running`, `completed`, `failed`
- `kind`
- `progress`
- `started_at` / `finished_at`

### Optional natural-language candidate readback

For a completed NL job, an authorized `GET /api/v1/control/jobs/{job_id}` may
include `progress.candidate_normative_applicability_publication`. Runtime
reopens the selected compiled recursive-generation artifact and N4 source on
each read, checks their job/run/tenant/cell/profile binding, and recomputes the
candidate projection. A successful read includes
`progress.candidate_normative_applicability_projection` and
`progress.candidate_normative_applicability_projection_artifact_ref`. A later
GET, including after a Runtime restart, uses the durable job record and
retained CAS artifacts rather than worker memory. The projection is returned
only to an authenticated reader with `RUNS_VIEW` in the job's bound tenant and
cell.

If the pointer is absent, the original owner cannot be established, or the
reader is outside that scope, the private candidate fields are omitted. If an
authorized same-scope read finds a present pointer but cannot reopen or
revalidate its selected source, the publication is `unavailable` with a
`reason_code` and no projection or artifact ref; removing the selected source
has this outcome, while removing the pointer leaves the optional field absent.
The outbox does not expose this private family. The projection itself is marked
`authority_purpose: candidate_only`, with status, legal applicability and
currentness all `not_established`. If no Lex knowledge graph is selected,
`retrieval_status: missing_store` means no Lex search was established, not
that a completed search found no matches. This readback is separate from the
existing P20 normative disposition and grants no approval or promotion
authority. See the [Control Plane API reference](../reference/api/control.md)
for the response contract.

### Retained acquisition phase readback

For a receipt with an exact manifest profile, the registered filesystem CAS
guard reads the canonical JSON payload and selected manifest together. CAS
checks the tenant, cell and profile before loading the receipt, then checks that
the owner generation and manifest bytes still match. Runtime verifies the
receipt against its durable producer event. A missing event or a refused CAS
read prevents the phase from being returned as verified.

The persisted SQLite/CAS phase check reduced complete owner-generation reads
from 23 to 20, including the separate producer-event verification.

## 3. Inspect workers and the outbox

If a job is stuck or not progressing, inspect the operational endpoints:

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/workers"

curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/control/outbox"
```

Look for:

- whether a worker has an active lease;
- whether a job is stuck without a heartbeat;
- whether outbox events are accumulating without downstream consumption;
- whether the expected backend matches the actual deployment mode.

## 4. Use data endpoints as a separate operational layer

The control plane can prepare data as well as launch Scientist workflows:

- `POST /api/v1/control/data/discover`
- `POST /api/v1/control/data/resolve`
- `POST /api/v1/control/data/preview`
- `POST /api/v1/control/data/ingest`
- `GET /api/v1/control/data/connectors`
- `GET /api/v1/control/data/profiles`
- `GET /api/v1/control/data/binding-profiles`

Practical sequence:

1. Discover/resolve candidate datasets.
2. Preview coverage.
3. Ingest and obtain a `data_snapshot_ref`.
4. Launch the workflow run with the prepared snapshot.

## 5. Launch Lex jobs as a control-plane workload

For the Lex batch path:

```bash
curl -X POST "http://localhost:8000/api/v1/control/lex/trigger" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "cards_path": "data/lex/cards",
    "texts_path": "data/lex/texts",
    "output_dir": ".polisyos/lex-out",
    "resume": true,
    "execution_profile": "research"
  }'
```

Then use:

- `GET /api/v1/control/jobs/{job_id}`
- `GET /api/v1/control/lex/status/{pipeline_id}`
- `GET /api/v1/control/lex/graph/stats`

## 6. Understand the control-plane boundaries

The control plane does not replace the full runtime debug surface.

Use it for:

- launch/poll/operate;
- durable state;
- worker/outbox visibility;
- write-capable orchestration.

Move to the run/debug APIs when you need:

- a timeline;
- node outcomes;
- artifact lineage;
- evidence context;
- a decision-validity summary for a specific run.

## 7. Minimal operator route

To quickly understand system state, the usual sequence is:

1. `POST /api/v1/control/runs` or `.../lex/trigger`
2. `GET /api/v1/control/jobs/{job_id}`
3. if there is a problem: `GET /api/v1/control/workers`
4. then: `GET /api/v1/control/outbox`
5. if a run has been created: continue to `/api/v1/runs/{run_id}/timeline`,
   `/nodes`, and `/lineage`

## Rollback

For a local control-plane workflow, a safe rollback usually means:

1. Stop the runtime.
2. Remove the scratch SQLite state store if the control plane used a local file.
3. Clean up temporary CAS/data outputs only in the experimental directory.

If the issue has reached the release/canary level, follow the operator runbooks
instead of deleting state manually.

## Troubleshooting

- If launch returns `400 missing_data_source`, provide one of the three fields
  in `data_source`.
- If a `job_id` exists but there is no progress, inspect `/workers` and `/outbox`
  before opening source code.
- If you already have a `run_id`, further triage is usually more effective
  through [Debug Failed Run](debug-failed-run.md).

## Next steps

- For deployment and environment policy, see [Deploy Runtime](deploy-runtime.md).
- For failure triage, see [Debug Failed Run](debug-failed-run.md).
- For the full endpoint catalog, see the [Control Plane API reference](../reference/api/control.md).
