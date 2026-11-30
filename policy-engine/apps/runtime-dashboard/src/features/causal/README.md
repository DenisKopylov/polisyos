# Causal feature

Owner: `team-frontend`

## Responsibility

This feature owns the reusable causal-graph presentation used by the Runs
Causal tab: graph node and edge types, layouts, canvas and controls, structural
path panels, comparison views, and identification, transport, adjustment-set,
and pipeline-progress displays. It owns no route, API client, artifact schema,
or causal-evidence admission.

## Public boundary

Cross-feature consumers import from `@/features/causal`, exported by
`index.ts`. The `components/`, `layouts/`, and `panels/` barrels organize this
feature's internal implementation; consumers should not reach into those
directories.

Run-data loading, the current `causal_graph` / `causal_dag` extraction, graph
candidate normalization, the fallback graph, and browser-local draft
persistence belong to
[`features/runs/routes/tabs/CausalTab.tsx`](../runs/routes/tabs/CausalTab.tsx).
Keep that adapter and this rendering feature as separate owners.

## Evidence and authority boundary

The graph types and displays are presentation state. In particular,
`CausalDraftIdentificationDisplay` is marked `candidate_display`, pipeline
progress is marked `progress`, and the path panel labels its output as
structural only. The current Runs adapter treats graph payloads as candidates:
it keeps uniquely identified nodes and edges, marks retained edges
`unidentified`, removes effect and method fields, and derives structural paths.
Its fallback and locally persisted drafts are also exploratory views.

These diagnostics do not establish an identified causal effect, admitted
evidence, transport approval, or workflow authority. Such claims must come
from the owning validated evidence and runtime surfaces; they must not be
inferred from graph shape, labels, counts, or display state.

See the [feature-module conventions](../README.md) and
[authoring contract](../AUTHORING.md).
