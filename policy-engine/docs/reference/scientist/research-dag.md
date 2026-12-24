# Scientist Research DAG

Related references: [Scientist](index.md), [Claims](claims.md), [Workflows](workflows.md), [Best-in-class readiness](best-in-class-readiness.md).

Owner: `@scientist-owners`
Backup owner: `@platform-owners`
Source of truth: `src/polisyos/scientist/methods/research_dag/**`, `src/polisyos/core/contracts/execution_plan.py`, `src/polisyos/core/contracts/foundry.py`, `src/polisyos/scientist/orchestration/engine/executor.py`, `src/polisyos/scientist/evidence/provenance/run_dag.py`, `src/polisyos/scientist/agent/tools/tool_loop.py`, and `tests/unit/scientist/methods/research_dag/**`.

The Research DAG is the Phase 1.2 sidecar that turns a Scientist research run
into a typed, replayable graph. It is not a raw LLM transcript. It records the
high-level path from question, plan, source acquisition, source read,
extraction, verification, synthesis, critique, governance and publication.

## Contract

`ResearchDAGArtifact` is CAS-persisted with `kind="scientist.research_dag"` and
is linked from runtime state as `research_dag_ref`.

Core types:

- `ResearchDAGNode`: typed research action with producer, summary,
  artifact refs, claim ids, fingerprints, safety labels and redacted metadata.
- `ResearchDAGEdge`: typed dependency/support/refutation/gating edge.
- `ResearchDAGArtifact`: run/workflow envelope with optional `claim_ledger_ref`
  and `hidden_content_redacted=true`.

The sidecar is additive. Existing runs without `research_dag_ref` remain
loadable and render `research_dag_status = "legacy_missing"`. Current writers emit
`ResearchDAGArtifact` schema `1.2`. Readers accept schema `1.0` without audit
rows and schema `1.1` with method-branch audits. Search ledger audits require
schema `1.2`.

## Execution plan search

The execution plan loop persists an `ExecutionPlanSearchLedger` and reads it
back before reporting `cold_read_verified` under
`telemetry["execution_plan_search_ledger"]`. A failed read yields
`not_confirmed` with the exception type. Search completion and the scope of
the candidates considered remain separate fields. Repeated evaluations count
towards the observed budget even when their artifact references coincide.

A reader of a DAG with ledger audits resolves each selected ledger and
rebuilds the projection. A different candidate on the selected evaluation,
a missing source profile or a substituted audit fails reconciliation. The
ledger describes the observed search. It gives no permission to select an
intervention or to publish an effect.

## Method Execution Branch Audit

The method-branch projection accepts a typed `ExecutionPlan`, method catalog
snapshot, normalized preflight report, and Foundry `MethodExecutionBundle`,
with a pinned artifact ref for each input. It recomputes the content bindings
and validates the normalized dependency resolution when it is present; a
missing resolution is recorded as a limitation. With a read-only artifact store,
it reads the selected `ProgramGraph` manifest and recomputes the compiler lineage
through `program_graph_input_refs`, including the exact `execution_plan_source`
and `preflight_report` refs and selected profiles. It records planned order,
method identity, execution status, input/output refs, and available runner
measurements. Missing occurrences, mismatched identities, unresolved
dependencies, and unpinned lineage remain explicit limitations; they do not
become successful execution evidence.

The Research DAG retains the exact source profiles for the branch audit.
On load, the reader resolves those profiles, reloads the plan, catalog,
preflight and bundle, and compares the rebuilt audit with the persisted one. If the reader is absent, the
manifest is unavailable, or its selected inputs do not match the exact plan and
preflight refs, the audit records `execution_plan_binding_status =
"not_established"` and remains partial. Older Research DAGs and graph manifests
remain readable; they simply cannot receive a reconciled branch status without
those edges.

Replay reports a pinned, reconciled branch as `receipt_only`; this means the
stored audit is available, not that the method ran again. A partial or unpinned
branch is reported as unavailable. Target binding and uncertainty binding
remain `not_established`, so this audit does not prove a causal effect or bind
an execution to a policy claim. Trajectory comparison reports added, removed,
and changed branch audits, and source invalidation identifies affected audit
ids.

The projection is currently a callable adapter with semantic unit coverage;
there is no production orchestration call site for it yet. The selected-workflow
Research DAG integration below still persists the existing workflow sidecar.

## Integrations

Phase 1.2 integrates the sidecar through:

- workflow finalization in `engine/executor.py`;
- selected workflow dispatch in `workflows/builder.py`;
- trace attributes in `engine/trace_attributes.py`;
- checkpoint metadata compatibility in `engine/checkpoint.py`;
- provenance projection in `evidence/provenance/run_dag.py`;
- tool-loop projection adapter in `agent/tools/tool_loop.py`;
- planning and decide hot paths through policy request planning, policy output
  bundles and decision packets.

When the feature flag
`scientist.best_in_class.wave1.phase1_2.research_dag` is enabled,
`scientist_policy_design`, `scientist_policy_verified` and
`scientist_causal_full` can persist a minimal `research_dag_ref`.

## Replay And Diff

DAG replay reconstructs the high-level research path with public-safe fields:
node type, producer, summary, artifact ids, claim ids and safety labels. It does
not include raw transcript text or raw untrusted tool output.

DAG diff compares:

- changed sources;
- changed claim ids;
- changed governance or publication outcomes;
- added and removed nodes.

This is the Phase 1.2 minimum. Wave 2 expands invalidation and comparison depth.

## Untrusted Text

Raw untrusted web/page text is never stored as instruction-bearing context in
the Research DAG. Tool and source projections store:

- content fingerprint;
- content character count;
- redaction flag;
- safety labels such as `untrusted_tool_output`,
  `raw_content_redacted` and `prompt_injection_candidate`.

Hidden benchmark, private eval, hidden eval and raw transcript metadata are
removed from the public DAG path. Hidden benchmark/private eval artifact refs
are also excluded from builder output and rejected by the model validator if
they reach a public artifact.

The artifact validator enforces unique node ids, matching run/workflow ids,
non-orphaned edges and acyclic edges. This keeps the sidecar replayable as a
DAG rather than a loose event log.

## Feature Flags

| Flag | Default | Role |
| --- | --- | --- |
| `scientist.best_in_class.wave1.phase1_2.research_dag` | off | Persist Research DAG sidecar for selected workflows. |
| `scientist.best_in_class.wave1.phase1_2.require_research_dag_for_publication` | off | Fail decision packet publication when `research_dag_ref` is missing. |

Production starts with sidecar off. Staging can enable shadow sidecar writes.
The publication requirement remains opt-in until Wave 1 closeout.

## Validation

```bash
uv run pytest tests/unit/scientist/methods/research_dag -q
uv run python tools/ci/check_scientist_best_in_class_phase1_2.py --repo-root . --output-format json --require-passing
uv run pytest tests/repo_quality/tools/test_scientist_best_in_class_phase1_2.py -q
```
