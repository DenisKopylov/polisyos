# Runtime API Outage

Related how-to: [Deploy Runtime](../how-to/deploy-runtime.md),
[Use Control Plane](../how-to/use-control-plane.md),
[Debug Failed Run](../how-to/debug-failed-run.md).

> Use this runbook when the runtime HTTP surface is fully or partially unavailable:
> health, runs, artifacts, control-plane endpoints, or the operator
> dashboard has become unusable.

Owner: `@runtime-owners`
Historical validation receipt: `2026-04-17` — recorded against the runtime contract and observability evidence available then; this is not a fresh runtime check.
Evidence path: `docs/archive/reports/core-runtime-closeout.md`; `docs/archive/reports/platform-acceptance.md`; `tests/unit/runtime/http/test_runtime_api_contract_hardening.py`
Rollback path: restore the last known-good deployment, preserve read-only access when possible, and block new risky changes until the service is stable.

## Operational Metadata

| Field              | Value                                                                                                                                                                                    |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Primary owner      | `@runtime-owners`                                                                                                                                                                        |
| Coordination owner | `@platform-owners`                                                                                                                                                                       |
| Historical receipt | 2026-04-17, D1-L1 documentation validation pass; historical record only, with no current runtime verdict                                                                                 |
| Evidence anchors   | `tests/unit/runtime/http/test_runtime_api_contract_hardening.py`, `tests/unit/runtime/http/test_runtime_api_observability.py`, `tools/ops_runners/runtime/check_runtime_api_contract.py` |
| Rollback posture   | restore last known-good deployment, preserve read-only surface when write path is the failing branch                                                                                     |

## Symptom

- `/health` or `/ready` does not respond or returns `degraded` or `5xx`;
- `GET /api/v1/runs`, `GET /api/v1/runs/{run_id}`, or
  `POST /api/v1/control/runs` fail at scale;

- The dashboard shows `Health: unavailable`, and `/platform` or `/runs`
  cannot load data;

- An alert family for DAG success rate, runtime latency, agent error spikes, or
  connector errors enters `warning` or `critical`.

## Likely Causes

- Runtime boot failure in `create_runtime_api_app(...)`;
- A bad deployment or configuration drift in authz, OIDC, OPA, or state-store variables;
- Degradation of the Postgres/SQLite state store, worker backend, or outbox consumer;
- upstream dependency outage: Keycloak, OPA, LLM gateway, external connectors;
- Resource exhaustion, saturation, or deadlock among control-plane workers.

## Timeline Capture Expectations

Start a single incident timeline immediately:

- The UTC timestamp when symptoms began and who noticed them first;
- environment, deployment SHA, execution profile;
- failing URL, HTTP method, status code, request ID, trace ID;
- affected routes: `health`, `runs`, `artifacts`, `control`;
- Active alerts and dashboard snapshots;
- Configuration or deployment changes in the 60 minutes before the incident;

## First Triage Steps

1. Confirm the blast radius:

   ```bash
   curl -i http://localhost:8000/health
   curl -i http://localhost:8000/ready
   curl -i http://localhost:8000/api/v1/health
   ```

2. Check the read and control surfaces separately:

   ```bash
   curl -i -H "Authorization: Bearer $TOKEN" \
     http://localhost:8000/api/v1/runs

   curl -i -H "Authorization: Bearer $TOKEN" \
     http://localhost:8000/api/v1/control/workers

   curl -i -H "Authorization: Bearer $TOKEN" \
     http://localhost:8000/api/v1/control/outbox
   ```

3. If a known `job_id` or `run_id` is available, inspect durable state:

   ```bash
   curl -H "Authorization: Bearer $TOKEN" \
     http://localhost:8000/api/v1/control/jobs/$JOB_ID

   curl -H "Authorization: Bearer $TOKEN" \
     http://localhost:8000/api/v1/runs/$RUN_ID/timeline
   ```

4. Switch to the trusted dashboards:
   `slo-overview`, `executive-overview`, `scientist-agents`,
   `security-phase4`.

5. If the outage looks like configuration drift, compare the runtime environment with the last
   known-good deployment instead of editing environment variables at random.
6. For `content_addressed_storage_timeout`, check the operation and wait
   disposition. A running worker can finish after the request stops waiting.
   The guard can make one fresh attempt for an eligible immutable read. For a
   timed-out mutation, use the operation's idempotency identity and inspect the
   durable job, receipt, and event before sending another request. See the
   [CAS or OPA outage runbook](cas-opa-outage.md) for dependency triage.
   For a stock CAS JSON write, inspect `write_phase_status` and `write_phase`
   on `runtime_dependency_guard_failure_observed`. `not_started` means no
   write phase has been observed. For an active phase, compare its elapsed
   time with the recorded completed phases and the executor queue wait.
   `failed` preserves the last observed phase and `finished` records the
   writer returning. Establish durability from the job, receipt, and event
   readback above.
7. For a rejected natural-language launch with a job ID, read its persisted
   progress and its linked admission attempt. The preflight failure and report
   reference identify the failed phase. The attempt's typed producer observation
   determines whether the provider call is established, absent or unresolved.
8. For `runtime_shape.ir_fragment.invalid`, retain the selected component ID and
   version and the compliance issue. Compare the value produced by that exact
   registration with the current registry-fragment contract before considering
   the component for use again.

### Advisory memory triage

1. Read the job and run timeline with the authenticated operator for the same
   tenant and cell. Record the job ID, Core run ID, attempt, requested opt-in,
   and compiled result reference. Confirm the persisted submission has the
   opt-in and the worker held the current attempt before checking selection.
2. Look for `ADVISORY_MEMORY_PRE_USE_COMMITTED` in phase
   `runtime.control.n4.advisory_memory`. If present, retain the request, lesson,
   and influence references with their manifest-profile selectors. Use the
   same-scope custody reader to compare the influence's
   `n4_prepared_input_sha256` with the recorded N4 draft request digest. The
   generic content route returns `403 artifact_tenant_unscoped` for the private
   influence artifact.
3. If the event is absent, check the selected registry profile and the lesson's
   scope, current index entry, and expiry. A withdrawal before the final
   lease-bound check leaves the original draft input and no pre-use event.
   A preliminary CAS write can still exist. Reopen the completed job through a
   fresh API instance to verify the persisted result.

The selected and withdrawn cases in
`test_n4_advisory_memory_retention_served.py` verified both outcomes with a
controlled source and fresh result reads with zero extra N4 drafts. See
[advisory memory admission and custody](../reference/security-compliance.md#advisory-memory-admission-and-custody).

### Historical anchor acceptance triage

1. Keep the requested query, cutoff, signed acceptance receipt, lineage key
   and exact append reference together. Open that frame through the configured
   custody repository, including the selected archive when required.
2. Compare the persisted frame and the signed references before running the
   acceptance verifier. Preserve `anchor_query_or_lineage_mismatch` when the
   frame is missing or does not agree. Inspect the issuer status separately
   when verification is withheld.
3. Reopen a known current receipt and the exact historical query through a
   fresh configured owner. Compare their recorded authority scopes before
   using either result in an audit export.

## Rollback / Mitigation

- Restore the last known-good deployment or release candidate;
- If only the write path is affected, temporarily limit the `POST` workload and
  preserve the operators’ read-only surface;

- If an optional security or dependency sidecar is involved, a temporary bypass
  requires an explicit incident-commander decision and a timeline entry;

- Reduce ingress load or concurrency if saturation, rather than a logic fault,
  is the cause;

- Do not start migrations, contract refreshes, or dependency bumps until
  the service is stable.

## Escalation Owner

- primary: `@runtime-owners`;
- incident coordination: `@platform-owners`;
- Supporting owners: `@frontend-owners` for operator UX and affected subsystem
  owners for downstream remediation.

## Follow-up Checklist

- Request IDs, trace IDs, and related logs were preserved;
- Dashboard panels actually used during triage were attached;
- The rollback or mitigation point and its effect were recorded;
- Alert routing was updated if the signal reached the wrong owner;
- If the outage was silent for dashboard users, a synthetic check or
  frontend UX signal was added.

## Blameless Postmortem

### What Went Well

- Which signal provided the fastest accurate detection;
- Where correlation across `alert -> dashboard -> trace/log -> runbook` worked quickly;
- What reduced MTTR.

### What Went Poorly

- Where correlation IDs were missing;
- Which alerts were too late or noisy;
- What had to be recovered from chat instead of system artifacts.

### Action Items

| Action item                                                         | Owner              | Due date   | Status |
| ------------------------------------------------------------------- | ------------------ | ---------- | ------ |
| Add or improve detection for the specific failing route/dependency  | `@runtime-owners`  | YYYY-MM-DD | open   |
| Close the config, scaling, or dependency gap that caused the outage | affected owner     | YYYY-MM-DD | open   |
| Update dashboard, alert, or runbook routing if triage was slow      | `@platform-owners` | YYYY-MM-DD | open   |
