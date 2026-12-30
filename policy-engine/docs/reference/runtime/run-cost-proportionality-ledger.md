# Run-Cost Proportionality Ledger

Owner: `@runtime-owners`
Source of truth: `src/polisyos/runtime/quality/run_cost_proportionality.py`, `src/polisyos/runtime/quality/scorecard.py`, `schemas/runtime_quality/policy_design_run_cost_proportionality_ledger_v2.schema.json`, and `tests/unit/runtime/quality/test_run_cost_proportionality.py`

Wave 30 records Policy Design Case evidence-production cost and timing. A v2
ledger can preserve the measurements that are established while marking absent
amounts `not_established`; this partial record is not sufficient for a monetary
proportionality or best-in-class cost claim.

The current ledger schema is
`policyos.runtime.policy_design_case.run_cost_proportionality_ledger.v2`.
V1 payloads remain available for historical review and are marked
`historical_unverified`; they cannot satisfy a current cost or benchmarking
gate.

## Ledger Inputs

| Ledger field | Source evidence |
| --- | --- |
| `runtime_performance_budget` | Selected runtime performance budget |
| `foundry_cost_model` | Selected Foundry method report |
| `scientist_budget` | Selected Policy Design Case and its synthesis cost records |
| `doe_search_budget` | Selected Policy Design Case search-budget records |
| `provider_cost` | Selected provider model quality ledger |
| `elapsed_time_budget` | Selected performance evidence and its observed duration |
| `human_review_burden` | Selected human review calibration report |
| `evidence_depth_budget` | Selected Policy Design Case evidence and stopping rule |

Each source must be an exact selected JSON artifact. Writers and cold readers
recompute values that the source establishes. Missing actuals and budgets are
stored as null with an explicit `not_established` status, never as zero. A full
monetary total is emitted only when every included monetary component has a
recomputed actual and budget. Elapsed time and exact priced components remain
available even when the runtime-compute total is incomplete.

V2 also validates each source manifest against its ledger role: artifact kind,
schema name and version, and the registered producer identity must match. The
Policy Design Case may serve its case-derived fields, and the same performance
budget artifact may serve cost and elapsed-time fields. A provider ledger cannot
stand in for a human-review report even if its JSON contains matching values.
The performance source uses the `performance_budget_ref` selected ref and the
`runtime.canary_performance_budget` / `polisyos.runtime.CanaryPerformanceBudget`
v2.0 contract, producer `tools.ops_runners.runtime.canary_evidence` v2.0, and
payload schema `policyos.canary_performance_budget.v2`. Its closed payload
contains timing phases and a recomputed summary; it rejects cost fields because
the producer does not meter host/runtime dollars. A verified Policy Design Case
owner scope can bind the source to job, control run, Core run, attempt and exact
case ref. Without that verified binding, its timing actual remains
`not_established` for a v2 run-cost claim. Persistence and cold reads apply the
same role, binding and summary checks.

## Attempt Binding

V2 binds `job_id`, control `run_id`, explicit attempt number, terminal state,
effective profile, completion event id and payload digest, completion outbox id,
and indexed Core run id. The scorecard obtains this binding from the source join
across ControlJob, its terminal event and outbox, the indexed run, and a fresh
typed job response. Later claim consumers must supply a freshly reconciled
owner source again. A run id cannot identify an attempt or establish completion.
Elapsed time is independently reconciled only when the selected performance
artifact carries the same verified scope and its `control.job_total` duration
matches the current owner timestamps.

## Evidence-Depth Rule

The evidence-depth budget is proportional to authority level, public impact,
observed heterogeneity, effective independent evidence count, and the stopping
rule and decision. A stopped run with too little independent evidence fails
closed unless the case contains a valid typed blocker. High-cost low-impact runs
also require explicit proportionality evidence or a typed blocker.

## Scorecard Gate

The scorecard gate is `policy_design_wave30_run_cost_proportionality`. If a
serious scorecard call receives runtime/source evidence but no ledger, it
projects and persists V2 when selected source payloads can be reopened and the
current terminal attempt source is available. The cold reader repeats the
semantic projection before accepting the ledger. A partial monetary record is
retained with a warning; best-in-class consumers withhold cost claims until the
actual total and budget are both fully recomputed. Missing sources, mismatched
values or a conflicting attempt are rejected.

The present producer has no exact per-attempt host/runtime USD meter. A full monetary positive
requires a separately typed and persisted source that records
actual host charges and a scoped budget for the same job/run/attempt, with an
explicit currency and a verifiable pricing or invoice basis. LLM/provider spend
cannot stand in for host compute, and elapsed time cannot be converted to USD
without that source.

Typed run-cost blocker records use `status: blocked`, `code`, `message`,
`evidence_ref`, and `runtime_event_ref`. They are the only acceptable substitute
for a missing ledger at the Wave 30 exit fence.

The ledger makes evidence-production cost reviewable. It does not establish that
the cited evidence is admissible, that an intervention has a causal effect, or
that an output is authorized for publication.
