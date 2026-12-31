# Coalesce authorized acquisition while preserving separate task lineage

**Decision.** When two autonomous managers delegate the same unresolved problem, share a pure acquisition only after the full typed scope and existing access authority agree. Keep each manager’s request and analysis separate. Equal wording is not sufficient for identity, and different wording is not sufficient to rule it out.

**Prior-work boundary.** The earlier taskmarket notes cover assignment, replication, and worker error lineage; `teamscience-00.md` covers shared memory and result exposure. They leave semantic equivalence across separately issued hierarchies and the concurrent acquisition race open.

## Confirmed PolicyOS path

On the current `codex/policyos-unified` checkout, `scientist/agent/workers.py::WorkerTaskEnvelope` takes a caller supplied `task_id` plus objective, constraints, source policy, and routing/dependency fields, with no semantic work key or tenant/audience field. `scientist/agent/supervisor.py::_validate_worker_graph_inputs` refuses duplicate IDs within one run before reservation or invocation. Its existing test exercises both orderings of `a`, duplicate `a`, and `a__2` across all modes; no worker call occurs and reservations stay unchanged. This guards dependency identity, not task equivalence across runs.

Results bind to task ID, worker, and route. `ScopedSearchRequest` includes rule version, claim/gap, source, entity, jurisdiction, population, date, and corpus ref; its worker persists a bundle, reopens and verifies it, and returns `scoped_result_ref` plus candidate refs. Replay binds one artifact to one full request, but does not elect a cross-hierarchy acquisition. No tenant/audience grant appears here, so permission cannot be inferred. Cross-hierarchy coalescing is `bridge_missing`; the alias, scope, and race property is `semantic_test_missing`.

## Exact-key foil and correlated-error evidence

In `golang.org/x/sync` v0.12.0, `singleflight.Group.Do` keys an in-flight call by exact `string` equality. A duplicate waits for that call and receives its result; completion deletes the key. `TestDoDupSuppress` holds the first call open while ten callers enter, then checks all receive `bar` and function calls are fewer than ten. `TestForget` covers overlapping generations: after `Forget`, a second call starts while the first is blocked, and completion of the first must not delete the second. This is an in-flight concurrency primitive, not semantic equivalence, durable coordination, or an authority grant. [Pinned `Do` implementation](https://github.com/golang/sync/blob/v0.12.0/singleflight/singleflight.go) · [matching tests](https://github.com/golang/sync/blob/v0.12.0/singleflight/singleflight_test.go)

Kim et al. find 60% wrong-answer agreement for model pairs on one leaderboard; shared provider/architecture and model accuracy track higher agreement. Their benchmarks do not estimate PolicyOS task equivalence, but caution against counting repeated, differently worded LLM work as independent corroboration. [Correlated Errors in Large Language Models](https://arxiv.org/html/2506.07962)

Wynn, Satija, and Hadfield find debate sometimes lowers accuracy despite stronger-agent majorities; correct-to-incorrect flips correlate with peer agreement. Their QA benchmarks do not establish policy workflow effects, but show that agreement is not independent validation. [Talk Isn’t Always Cheap](https://arxiv.org/html/2509.05396)

## Proposed decision and distinguishing replay

Use four identities. A manager task stays unique by hierarchy, task ID, and claim obligation. An acquisition identity covers only the exact source operation and its resolved scope. Evidence lineage identifies which source bytes support any returned artifact. An analysis identity keeps separate conclusions separate even when they read the same artifact. Similarity may suggest a match for review, but cannot authorize it.

Reuse the scoped Scholar request and CAS result boundary; add a replayable cross-manager acquisition mapping only if a consumer needs it. Bind the key to corpus reference and rule version, source operation, jurisdiction, population, date, filters, output contract, and existing share permission. Keep each manager’s wording and claim receipt. Because the full request preserves wording, the bridge must prove scope equivalence without rewriting either request. Use an atomic shared claim or lease for the race, recording owner, waiters, attempts, failure/completion, and result reference. Partial or timed-out corpus stays unavailable; new corpus/date means a new key, and late stale results cannot close a current obligation. Keep state-changing effects separate.

Replay a pinned synthetic corpus with one eligible artifact `R`. Concurrently, A asks for the official end-of-2025 capacity table and B uses different wording for the same typed scope, date, corpus, source set, and authorized audience. Oracle: one acquisition, one returned ref `R`, two manager-use receipts, one source lineage, and two separate claim analyses. Control A2 keeps A’s wording but changes `population_scope` and `as_of`; it gets a second acquisition and ref. A third manager with no share grant receives no ref. An independent critic using `R` creates a separate analysis record, not a second source lineage.

Falsify this recommendation if existing consumers already prove the same cross-run behavior without the mapping, if exact same-scope race runs produce more than one acquisition, or if changing scope, date, corpus, or permission still reuses `R`. Also stop if shared acquisition does not reduce a measured external call or cost while preserving both consumers’ required outputs. No tests or experiments were run for this research note.

**Pattern pass.** P02 and P12 govern the missing bridge and producer handshake; P05 limits sharing authority; P08 binds date and freshness; P10 supplies a semantic replay; P13 charges added coordination; P14 keeps shared source lineage from inflating independence; P15 keeps a similarity match candidate-grade.
