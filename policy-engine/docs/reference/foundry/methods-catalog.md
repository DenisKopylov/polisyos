# Foundry Methods Catalog

Related explanation: [Causal Engine](../../explanation/causal-engine.md).

The Foundry method catalog is the typed ABI for reusable scientific
computations. It describes method inputs, outputs, backend posture, runtime
availability, and selection metadata. Historical phase labels belong to the
remediation plan; they are not capability or release statuses.

Historical freshness receipt: 2026-04-17 (an earlier documentation pass; not a
current verification receipt).
Owner: @foundry-owners
Source of truth: `src/polisyos/foundry/methods/**` and the catalog snapshot producer at `src/polisyos/foundry/methods/catalog/snapshot.py`.
Source inspection pin: `c35222b3dcf103338175cf300c5fe9487e6416f3`.
Evidence level: implementation source inspected at this pin; linked tests were not run for this docs-only review.

## When to Use This Surface

- Use catalog facades when a planner, authoring flow, or CLI needs to discover
  methods without eagerly importing every backend dependency.

- Use `rank_method_catalog_entries()` and `advise_methods()` when a workflow
  needs a runnable method recommendation with backend, fidelity, determinism,
  and truthfulness metadata.

- Use `link_methods()` and `check_linkable()` before materializing a DAG edge so
  compatibility failures happen at planning time.

- Use `build_method_capability_matrix()` when docs, CI, or operators need a
  machine-readable view of runnable and blocked methods.

- Use `polisyos.foundry.extensions.bootstrap_foundry_method_registry()` when
  providers arrive through `polisyos.foundry_methods`. Builtin and external
  methods both pass through this component path before reaching
  `MethodRegistry`.

## Generated Inputs

This page is manual, but its inventory claims are grounded in generated
`MethodCatalogSnapshot`, capability-matrix, and operator-evidence payloads.
Regenerate those inputs with the Python APIs that back the CLI:

```bash
uv run python - <<'PY'
from polisyos.foundry.methods.catalog.snapshot import (
    build_method_capability_matrix,
    build_method_catalog_snapshot,
    build_method_operator_evidence,
)

snapshot = build_method_catalog_snapshot(run_id="docs")
print(snapshot.snapshot_id)
print(len(build_method_capability_matrix(snapshot, runnable_only=True)))
print(build_method_operator_evidence(snapshot, runnable_only=True)["runnable_count"])
PY
```

The operator CLI mirrors these surfaces through `polisyos-foundry catalog`,
`capabilities`, `evidence`, and `advisor`. For machine-readable automation,
prefer the Python APIs above: current CLI `--json` runs may include registry
bootstrap logs before the JSON document on stdout.

## Architecture Layers

| Layer                | Contract                                               | Responsibility                                                                                              |
| -------------------- | ------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------- |
| Method ABI           | `FoundryMethod`, `MethodSignature`, `MethodMetadata`   | Declares slots, params, backend, determinism tier, and use/not-use guidance.                                |
| Registry/discovery   | `polisyos.foundry.extensions`, `MethodRegistry`        | Discovers builtin and external method plugins, loads methods lazily, and keeps version resolution explicit. |
| Backend dispatch     | `MethodRunner`, `MethodDispatcher`, `MethodResult`     | Executes one protocol-compliant method on JAX, NumPy, solver, Ray, or Bayesian-style runtimes.              |
| Specialization/cache | `Specialization`, `BackendSpec`, `CompilationCache`    | Reuses compiled variants for static params, shapes, and backend fingerprint.                                |
| Evidence/artifacts   | `MethodArtifact`, `ChainArtifact`, `ExecutionEvidence` | Persists immutable receipts linking source/signature hashes, chain structure, RNG, and device metadata.     |

## High-Signal Entry Points

| API                                   | Use it when                                                                                         |
| ------------------------------------- | --------------------------------------------------------------------------------------------------- |
| `ensure_all_methods_registered()`     | A registry needs every shipped catalog family loaded.                                               |
| `bootstrap_foundry_method_registry()` | A registry needs builtin plus installed `polisyos.foundry_methods` plugins loaded through one path. |
| `build_method_catalog_snapshot()`     | Release gates, docs, or operators need an immutable registry snapshot.                              |
| `build_method_capability_matrix()`    | A consumer needs runtime applicability and replay metadata.                                         |
| `advise_methods()`                    | A planner needs a ranked answer to "which methods fit this problem?"                                |
| `suggest_alternative_methods()`       | A selected method is unavailable or not runnable.                                                   |
| `suggest_adapter_methods()`           | Two methods do not link directly.                                                                   |
| `authoring_catalog_payload()`         | Prompt or docs generation needs a compact family summary.                                           |

## Selection History

`SelectionHistoryStore` keeps execution outcomes used by Foundry's advisor and
runtime predictor. Its `MethodExecutionRecord.timestamp` is the time the
execution record was made; the rolling `success_rate()` window uses that value.
It is selection telemetry, not a source-validity, observation, transaction,
policy-effective, or evidence-currentness time.

The global store is process-local. A new process does not populate its in-memory
history by reading the JSONL file automatically. Configure the user-state root
with `POLISYOS_FOUNDRY_STATE_HOME` or pass an explicit `persist_path`, then call
`import_jsonl()` when the persisted history is intentionally needed. Import
validates every non-empty row before mutating the store. `clear_existing=True`
clears only after that validation succeeds; successful imports append to each
method's history in file order, so importing the same file again without
clearing adds duplicate rows.

This history supports advisory method selection and runtime prediction. It does
not qualify a method, establish causal evidence, or authorize a recommendation.
The selection-history and direct transport claims below were inspected against
snapshot `d02335d79d2a026622a96c2fed7028b2e1ead31a`. Relevant source-level
coverage lives in `tests/unit/foundry/methods/selection/test_history_paths.py`
and `tests/unit/foundry/methods/catalog/causal/test_transport_check.py`; these
tests were not run for this documentation update.

## Direct Transportability Query

The causal catalog exports `solve_transportability()` for a caller-supplied
`SelectionDiagram` and treatment/outcome query. It validates the scalar graph
profile and returns a typed `TransportabilityResult`, including bounded or
unsupported outcomes when the selected path cannot establish a result. The
result is conditional on the declared graph and inputs: this solver does not
discover or verify real-world causal structure, establish that target data or
assumptions hold, or authorize a policy recommendation. See the causal package
README for its graph-admission and solver boundaries.

## Truthfulness Tiers

Catalog rows carry `truthfulness_tier` so docs and planners do not present every
method as the same implementation depth.

| Tier                 | Meaning                                                                        | Presentation rule                                                        |
| -------------------- | ------------------------------------------------------------------------------ | ------------------------------------------------------------------------ |
| `heuristic_baseline` | Fast proxy, heuristic, or baseline implementation.                             | Present as a baseline, not a production estimator.                       |
| `structural_scoring` | Structural, diagnostic, identification, or scoring logic.                      | Use for screening, planning, or diagnostics.                             |
| `production_method`  | Production-oriented estimator/mechanism surface with explicit runtime posture. | Select only within its declared input, assumption, and runtime contract. |
| `frontier_trainable` | Trainable or frontier method with stronger dependency/runtime assumptions.     | Present with operational cost and risk.                                  |

These catalog fields and method-specific tests describe bounded scientific
contracts. They do not assemble an end-to-end policy design, establish that a
study's identification assumptions hold, ground predicted effects in observed
outcomes, or authorize a recommendation. The implemented compile/execute,
design-composition, and grounding boundaries are described in [Causal Engine](../../explanation/causal-engine.md).

## Advisor Example

```python
from polisyos.foundry.methods import (
    DataCharacteristics,
    MethodAdvisorQuery,
    MethodSelectionCriteria,
    advise_methods,
    build_method_capability_matrix,
    build_method_catalog_snapshot,
)

snapshot = build_method_catalog_snapshot(run_id="R_docs")
query = MethodAdvisorQuery(
    criteria=MethodSelectionCriteria(
        preferred_family="causal.treatment_effects",
        required_data_modalities=("cross-section",),
        minimum_fidelity_tier="high",
    ),
    data=DataCharacteristics(n_obs=10000, has_instrument=False),
    runtime_budget_ms=250.0,
    limit=5,
)
answer = advise_methods(snapshot, query)
rows = build_method_capability_matrix(snapshot, runnable_only=True)
```

An explicit `requested_method_fqn` is still subject to the query's hard
eligibility constraints, including route membership, runnable status, and the
required data modalities computed as the deduplicated union of the runtime hint,
candidate-derived panel signal, and projected manifest targets. An incompatible
explicit request returns a blocked selection with the existing typed reason; malformed
modality input is refused rather than treated as absent. The selector does not infer or
perform a modality conversion.

## External Method Plugin

External packages publish one entry point in `polisyos.foundry_methods`:

```toml
[project.entry-points."polisyos.foundry_methods"]
"example.weighted_average" = "polisyos_foundry_method_example:weighted_average_plugin"
```

The entry point exposes a `FoundryMethodPlugin`:

```python
from polisyos.foundry.extensions import component_for_method

weighted_average_plugin = component_for_method(WeightedAverageMethod)
```

See `examples/extensions/foundry_method/` for the installable smoke package.
The older `polisyos.foundry.plugins` / `polisyos.plugins` surface is retained
only for agent-simulation domain plugins and is not a method-authoring path.

## Representative Families

This table is intentionally high-signal, not exhaustive. For the full current
inventory, use `build_method_catalog_snapshot()` or the `polisyos-foundry`
catalog/capabilities surfaces above.

| Family         | Primary namespaces                            | Notes                                                                                                         |
| -------------- | --------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| Causal         | `causal.*`                                    | Identification, estimation, bounds, sensitivity, DTR, transport, strategic response, frontier causal methods. |
| Bayesian/UQ    | `bayesian.*`, `validation.*`, `sensitivity.*` | Current shipped methods plus research-gated posterior-sampling roadmap.                                       |
| ML             | `ml.*`                                        | Classical and frontier nuisance, representation, survival, clustering, and transformer-style methods.         |
| Policy         | `policy.*`                                    | Welfare, MCDA, fiscal/macro/public-finance frontier surfaces.                                                 |
| Distributional | `distributional.*`                            | Inequality, poverty, mobility, and distributional-effect support.                                             |
| Optimization   | `optimization.*`                              | LP/MILP/convex/sequential/multiobjective and game-theory surfaces.                                            |

## Evidence Links

- Selection advisor:
  `tests/unit/foundry/methods/test_selection_advisor.py`

- Catalog snapshot:
  `tests/unit/foundry/methods/test_catalog_snapshot.py`

- Backend determinism:
  `tests/unit/foundry/methods/backends/test_backend_determinism.py`

- Cross-backend consistency:
  `tests/unit/foundry/methods/test_cross_backend_consistency.py`

- Causal estimator protocol:
  [`docs/adr/0018-causal-estimator-protocol.md`](../../adr/0018-causal-estimator-protocol.md)

## Reference

### ABI and Backend Contracts

::: polisyos.foundry.methods

::: polisyos.foundry.methods.backends.protocol

::: polisyos.foundry.methods.backends.dispatch

::: polisyos.foundry.methods.compiler.specialization

::: polisyos.foundry.methods.cache

::: polisyos.foundry.methods.artifacts

::: polisyos.foundry.methods.catalog.snapshot

### Family Facades

::: polisyos.foundry.methods.catalog

::: polisyos.foundry.methods.catalog.causal

::: polisyos.foundry.methods.catalog.econometrics

::: polisyos.foundry.methods.catalog.ml

::: polisyos.foundry.methods.catalog.bayesian

::: polisyos.foundry.methods.catalog.network

::: polisyos.foundry.methods.catalog.optimization

::: polisyos.foundry.methods.catalog.policy
