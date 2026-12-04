# Runtime Graceful Shutdown or Stuck Background Worker

Related reference: [Platform Architecture Diagrams](../reference/operations/platform-architecture-diagrams.md),
[Operations Reference](../reference/operations/index.md).

> Use this runbook when runtime shutdown hangs, long-lived connections do not
> drain, or background workers remain alive after the process should be
> stopping. Use the control queue checks when a Runtime scrape is healthy and
> eligible control jobs keep waiting for a worker.

Owner: `@runtime-owners`
Historical validation receipt (as recorded by this page): `2026-04-17` — lifecycle and resilience evidence available at that time; this is not a fresh validation.
Evidence path: `docs/archive/reports/core-runtime-closeout.md`; `tests/unit/runtime/http/test_runtime_api_write_path_hardening.py`; `tests/unit/runtime/http/test_resilience_guards.py`
Rollback path: capture lifecycle evidence, prefer one controlled restart, and avoid repeated hard-kill loops that destroy the signal needed for a fix.

## Operational Metadata

| Field              | Value                                                                                                                                                       |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Primary owner      | `@runtime-owners`                                                                                                                                           |
| Coordination owner | `@platform-owners`                                                                                                                                          |
| Historical receipt | 2026-04-17, D1-L1 documentation validation pass; no current runtime verdict                                                                                 |
| Evidence anchors   | `tests/unit/runtime/http/test_runtime_api_write_path_hardening.py`, `tests/unit/runtime/http/test_resilience_guards.py`, `src/polisyos/runtime/http/app.py` |
| Rollback posture   | capture lifecycle evidence first, then prefer one controlled restart over repeated hard-kill loops                                                          |

## Symptom

- deploy or local stop hangs during shutdown;
- `/ready` stays degraded or never transitions cleanly through stopping/stopped;
- live WebSocket or SSE clients do not disconnect after shutdown begins;
- worker leases or background threads survive after the main service should have
  exited.
- `ControlPlaneQueueOldestAgeHigh` fires when the age of the oldest eligible
  control job stays above 30 seconds for 10 consecutive minutes. The Runtime
  API can stay ready throughout that interval.

## Control Queue Triage

1. Check the alert's scrape target and the **Control Queue Wait** dashboard
   panel. The current oldest age covers pending jobs and running jobs whose
   leases have expired. Age is measured from job creation, including time before
   a lease expired. A successful read of an empty queue shows zero. A
   missing series leaves the queue state unknown. Use the scrape and dependency
   checks in [Runtime API Outage](runtime-api-outage.md) in that case.
2. Check `GET /api/v1/control/workers` using the deployment's authorized
   operator identity. With an incident's job ID and approved support scope,
   use `GET /api/v1/control/jobs/{job_id}/support-status` for the current
   disposition. Keep prompts, credentials, and document contents out of the
   handoff record.
3. Route the alert to `team-runtime` and involve `team-platform` for a P1 or
   cross-component outage. Record the age, target, lease state, and incident ID
   before a controlled worker restart or reassignment. Confirm that an eligible
   job was leased and that a useful outcome reached its normal consumer.

## Likely Causes

- blocked background worker or executor task;
- live collaboration hub or stream did not release connections cleanly;
- storage or control-plane close path is stuck in blocking I/O;
- shutdown order regression left a dependency open while its caller was waiting.

## Timeline Capture Expectations

- lifecycle state transitions observed in health;
- active worker count and any known stuck job IDs;
- whether the hang is reproducible only under load or also on idle shutdown;
- last deploy touching lifecycle, workers, streaming, or storage teardown.

## First Triage Steps

1. Capture `/ready` and `/api/v1/health` during shutdown.
2. Check active worker and live-stream state before forcing termination.
3. Record whether the process is blocked in:
   - worker close;
   - review/live connection drain;
   - store shutdown;
   - executor/task cleanup.

4. If possible, preserve logs and thread/task evidence before sending a hard
   kill.

## Rollback / Mitigation

- prefer one controlled restart after evidence capture over repeated kill loops;
- if one stuck job or connection is the trigger, isolate that workload before
  widening the shutdown timeout globally;

- use hard kill only after preserving enough evidence for a regression test;
- treat orphan worker cleanup as an audited operator action if it can affect
  durable state.

## Escalation Owner

- primary: `@runtime-owners`
- supporting: `@platform-owners`

## Follow-up Checklist

- add a regression test or shutdown drill for the reproduced hang;
- confirm no orphan thread, stream, or worker lease remains after recovery;
- update dashboards if lifecycle state failed to reveal the real blocker.

## Blameless Postmortem

### What Went Well

- whether lifecycle state exposed the failing shutdown phase quickly;
- whether graceful drain protected data integrity before force termination.

### What Went Poorly

- whether operators needed OS-level inspection because app-level signals were
  too weak;

- whether one dependency blocked shutdown of the whole runtime.

### Action Items

| Action item                                                     | Owner              | Due date   | Status |
| --------------------------------------------------------------- | ------------------ | ---------- | ------ |
| Add lifecycle or shutdown metric for the reproduced stuck phase | `@platform-owners` | YYYY-MM-DD | open   |
| Fix the blocking cleanup path and add a regression test         | affected owner     | YYYY-MM-DD | open   |
