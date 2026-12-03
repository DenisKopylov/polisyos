# Foundry Compile and Execute

Related explanation: [Causal Engine](../../explanation/causal-engine.md).

This page describes the current `polisyos.foundry.compile()`,
`build_input_bindings()`, and `polisyos.foundry.execute()` boundaries. A successful
execution records what the compiled program produced from its bound model state
and inputs. It is a model-conditioned simulation result, not an observed policy
effect or causal-validity decision.

Owner: @foundry-owners
Source of truth: `src/polisyos/foundry/compile/**`, `src/polisyos/foundry/data_plane/bindings.py`, `src/polisyos/foundry/execute/**`, `src/polisyos/foundry/validation/constraints_engine.py`, `src/polisyos/scientist/nodes/builtins/compile/compile_foundry.py`, `src/polisyos/scientist/nodes/builtins/simulate/run_simulation.py`, `tests/integration/foundry/test_typed_constraint_threshold_execution.py`, and the linked tests.
Evidence level: pinned source inspection for the historical entries and local compiled-graph integration for typed constraint thresholds.

Historical freshness receipt: 2026-04-17 (an earlier documentation pass; not a
current verification receipt). Historical source inspection is pinned to
[`bafca83bff9ff49eef1466bc491a8420b5cd1dbb`](https://github.com/DenisKopylov/polisyos/tree/bafca83bff9ff49eef1466bc491a8420b5cd1dbb).

## Runtime path

`compile()` accepts `policy_ref.kind == "ir.trinity_bundle"`. It resolves the
registry bundle, links and lowers the Trinity bundle, then persists lowered IR,
the `ProgramGraph`, `ExecPlan`, slot layout, TreasuryPlan, link report, and
`CompileReport` in CAS. Unsupported or malformed compilation returns a failed
`CompileResult` with a persisted failure report.

`build_input_bindings()` reads a Fabric `DataSnapshot` and registry slot
definitions. It validates explicit rules, or infers mappings from matching
payload paths when rules are omitted, then persists `FoundryInputBindings`, an
input-binding report, and the bound state snapshot consumed by `execute()`.
Unknown slots, duplicate binding IDs, or unavailable required values fail
binding.

`execute()` requires an `ExecPlanRef`, `FoundryInputBindingsRef`, and registry
bundle. It resolves the bound state snapshot. On success, it executes the
program graph, applies its state delta, and persists metrics, the state delta,
the post-step snapshot, and a `SimulationResult` with input/provenance edges.
Max-step, unsupported-mechanism, hard-constraint, or welfare-bound rejection
returns `ExecuteResult(ok=False)` before the post-step snapshot and
`SimulationResult` are persisted. Some failure results can retain intermediate
`derived_refs` emitted before validation; the rejected result has no
`simulation_result_ref`. A missing registry reference or unreadable input is an
invalid request and raises an error.

```mermaid
flowchart LR
    Trinity["Trinity bundle + registry"] --> Compile["compile()"]
    Compile --> Artifacts["lowered IR + ProgramGraph + ExecPlan + reports"]
    Snapshot["Fabric DataSnapshot + slot rules"] --> Bind["build_input_bindings()"]
    Bind --> Bound["FoundryInputBindings + StateSnapshot"]
    Artifacts --> Execute["execute()"]
    Bound --> Execute
    Execute --> Result["metrics + StateDelta + post-step snapshot + SimulationResult"]
```

The downstream boundary is the persisted artifact refs, not in-memory objects.
The Foundry reference facade exposes the same compile/bind/execute sequence to
Scientist nodes. `CompileFoundryNode` stores the compile report and derived refs
in `ExperimentState`; `RunSimulationNode` requires the exec-plan and input-
binding refs, records the simulation outputs, and materializes proof-bridge
artifacts. The basic bridge case covered by its behavior test is `SCENARIO`;
other inputs can produce `BOUNDED` or `BLOCKED`. The current bridge validator
rejects `IDENTIFIED` certification without an admitted producer/verifier. None
of these projections turns a Foundry run into an observed effect. See [Causal
Engine](../../explanation/causal-engine.md) for the separate design-composition
simulator and effect-grounding boundary.

## Selected mechanism executables

Trinity lowering binds each runtime mechanism to an exact registered method
version, its ABI, the imported kernel class, and the selected fidelity. A new
compile selects the latest semantic version within one method lineage. When two
lineages claim the same mechanism type, compilation reports the ambiguity.

An existing pinned plan resolves its saved version. A missing version,
changed imported class source, or unsupported fidelity refuses execution before
that mechanism emits patches. The source hash covers the resolved Python class.
A transitive dependency claim requires a verified environment profile.
Legacy payloads without a binding can still execute when their mechanism type
has one registered implementation. An ambiguous legacy type returns a refusal.
Runtime candidate admission reconciles the same binding against the model's
declared fidelity before it builds the simulation plan. Calibration uses the
saved fidelity unless an explicit calibration mode is applied.

## Ordered policy experiments

`PolicySpec` 1.1 activates the `priority_and_preconditions.v1` lowering rule.
An intervention with a lower numeric priority runs before interventions with
higher priorities. Equal or unset priorities leave ordering to the graph's
other dependencies. List `execution_prerequisites` to require specific
interventions to complete in the same step. A cycle fails compilation.

The compiler binds the selected Trinity, lowered rules, graph edges and
execution order through their CAS manifest profiles. Each ordering edge lets
the downstream selector and mechanism read the preceding writes. The native
schedule and actuation selection decide whether a prerequisite actually ran.
When a selected action requires an unavailable predecessor, execution reports
`ordered_composition_required_predecessor_unavailable` and withholds the
simulation result. An independently selected action can still run under the
same compiled plan and bound inputs.

`execute()` and ordinary `admit_execution_source()` check the ordered graph and
execution plan against the selected rule and manifest. Ordered plans use the
existing execution capture to retain each invoked, skipped or failed
occurrence. With zero selected metrics the compiler binds an empty metric
set for capture. The independent
[numerical integration check](../../../tests/integration/foundry/test_program_graph_ordered_composition.py)
compares both orders, the joint and independent arms, and the removed-edge
case. It uses candidate simulation state and fiscal outcomes.

## Typed constraint thresholds

`compile()` retains the full `MoneyValue`, `RateValue`, `CountValue`, or
`DurationValue` encoding in `LoweredIR` 0.2. `execute()` reopens it from CAS and
resolves the threshold and state slot units from the selected registry bundle.
When the lowered constraint omits its unit, the declared slot unit supplies
the binding. The evaluator checks matching currency and nominal year, rate
base, count label, or duration unit before comparing numeric values in the
slot's unit. A malformed encoding, an unresolved unit reference (including an
empty ID), or a mismatch fails execution validation before the comparison.

For a valid comparison, the `constraint_report` derived artifact records the
actual and expected values and the verdict. A hard violation leaves the report
available and returns no `simulation_result_ref`. The local
`test_typed_constraint_threshold_execution.py` opens a fresh CAS reader for
all four types, checks passing and violated constraints, and verifies refusal
of EUR on a USD slot at compile time.

## Optional feedback and source capture

An optional fixed-point `FeedbackConfig` asks Foundry to iterate the compiled
program's model mapping and persist a `FeedbackResult`, iteration trace, and
convergence certificate; configured runs may also persist Jacobian diagnostics
and an equilibrium-multiplicity report. A multiplicity report characterizes
solutions under its declared start/search protocol. It does not turn a model
equilibrium into observed causal evidence.

When `return_selected_profile=True`, compile, binding, and single-step execute
can retain the exact selected CAS manifest profiles. Foundry then writes a
`FoundryExecutionInputBasis`; the `SimulationResult` reports
`execution_source_status="single_step_basis"`. A feedback result has no
composed single-step basis and reports `feedback_uncomposed`. This source capture
binds the selected inputs and effective execution request; it does not establish
the source's scientific meaning, causal refinement, currentness, or authority.
Downstream source-bound consumers may impose stricter acceptance rules than the
Foundry execution API.

The compile/execute facade does not itself compose a design-wide individual,
pairwise, and joint run set. That path is owned by
`polisyos.runtime.quality.joint_simulation_horizon`; its trajectories are also
model predictions and remain subject to separate grounding checks.

## Registered SQL semantic input (FoundryInputBindings 1.3)

A registered SQL materialization can contribute a selected admission binding to
Foundry's initial-state input. The binding is tied to the owner's captured
materialization and the selected snapshot; Foundry reconciles the resolved
semantic binding against that state and the effective execution request before
admitting the source-bound result. This is a bounded candidate-input path, not a
claim that the observed database values are current or authoritative.

For `FoundryInputBindings` schema `1.3`, source admission replays semantic bindings through Core's
canonical readers and validators. The read-only semantic view is supplied by an
optional `semantic_input_reader()` factory on the existing bounded execution
reader. The base reader contract retains its three methods for selected
manifest, edge manifest, and typed-model reads. A legacy reader without the
optional factory remains compatible with that base protocol; when schema `1.3`
semantic replay is requested, the missing view causes refusal rather than an
unbounded fallback. Semantic reads charge the same aggregate source-byte budget
as the other selected reads, with the JSON and NPZ per-artifact caps still
applied.

This description is limited to the combined `FoundryInputBindings` schema `1.3` path and makes
no claim about semantic replay coverage for schemas `1.4` or `1.5`. A successful
candidate simulation does not grant protected C105 current-use permission or
publication authority. The E02 work plan (`E02-WORK-PLAN.md` at the repository root)
records an R5 PASS with wrong-source/path,
source/capture/profile/role-removal, strict-limit, and oversized-input controls,
plus a separate retained Foundry execution and fresh
canonical result-reader PASS. These checks qualify bounded candidate behavior,
not C105 permission or final lane acceptance.

## Minimal flow

```python
from polisyos.foundry import compile, execute
from polisyos.foundry.data_plane.bindings import build_input_bindings

compiled = compile(store, compile_request)
if not compiled.ok:
    raise RuntimeError(compiled.notes)

bindings = build_input_bindings(
    store,
    data_snapshot_ref=data_snapshot_ref,
    registry_bundle_ref=registry_bundle_ref,
)

result = execute(
    store,
    execute_request.model_copy(
        update={
            "exec_plan_ref": compiled.exec_plan_ref,
            "input_bindings_ref": bindings.input_bindings_ref,
            "registry_bundle_ref": registry_bundle_ref,
        }
    ),
)
```

## Source and behavioral evidence

| Behavior described | Code and test evidence at the pinned revision |
| --- | --- |
| Trinity-only compile emits CAS artifacts or a persisted failure report. | [Public compile API](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/foundry/compile/api.py#L18-L64), [artifact persistence](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/foundry/compile/trinity_compiler.py#L208-L335), [artifact consumer and malformed-input tests](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/tests/unit/foundry/compile/test_compile_artifact_contracts.py#L118-L166). |
| Snapshot and slot rules produce the binding artifacts consumed by execute. | [Binding producer](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/foundry/data_plane/bindings.py#L582-L775), [execute binding test](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/tests/unit/foundry/runtime/test_execute_input_bindings.py#L76-L115), [required-ref test](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/tests/unit/foundry/runtime/test_execute_requires_input_bindings_ref.py#L1-L13). |
| Execute writes result artifacts and returns failure for unsupported mechanisms or hard constraints. | [Execute API and result persistence](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/foundry/execute/api.py#L303-L357), [simulation execution path](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/foundry/execute/api.py#L422-L540), [quickstart behavior tests](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/tests/unit/foundry/facade/test_quickstart.py#L40-L67). |
| Scientist passes refs into compile/execute and materializes a typed simulation proof bridge. | [Compile node](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/scientist/nodes/builtins/compile/compile_foundry.py#L102-L180), [simulation node bridge path](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/scientist/nodes/builtins/simulate/run_simulation.py#L402-L452), [basic `SCENARIO` bridge test](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/tests/unit/scientist/nodes/builtins/simulate/test_run_simulation.py#L218-L267), [certification-status composition](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/ir/analytics/simulation_proof_bridge.py#L865-L889), [non-`IDENTIFIED` validator](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/ir/analytics/simulation_proof_bridge.py#L170-L183). |
| Fixed-point and multiplicity artifacts are opt-in; feedback execution remains uncomposed for selected-profile capture. | [Feedback result and report producers](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/foundry/execute/api.py#L710-L735), [feedback source status](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/src/polisyos/foundry/execute/api.py#L968-L988), [facade quickstart tests](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/tests/unit/foundry/facade/test_quickstart.py#L49-L67), [source-bound consumer tests](https://github.com/DenisKopylov/polisyos/blob/bafca83bff9ff49eef1466bc491a8420b5cd1dbb/policy-engine/tests/unit/scientist/methods/search/funnel/test_source_bound_risk_candidate.py#L721-L730). |
