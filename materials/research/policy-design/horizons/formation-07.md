# Generate a new procedure order from current permitted transitions

## Decision

Yes, a procedure can gain a never-recorded route order by composing registered transitions, provided each transition carries current permission and unresolved edges stay explicit. Start with deterministic bounded product-state search. Process mining can estimate observed timing and expose deviations. A language model can suggest candidates by naming registered edges. Neither historical frequency nor generated prose grants route permission.

## Confirmed path and gap

`WorkflowSpec` and `NodeInvocation` define DAG nodes, dependencies, conditions, retries and timeouts in `scientist/orchestration/engine/workflow_spec.py`. `WorkflowExecutor._execute_workflow` validates aliases and dependencies, resolves registered nodes, then topologically orders the declared graph. `policy_design_workflow_spec()` builds a fixed graph. It executes declared DAGs. No case-specific route proposal is evident.

The phase gate is `scientist/orchestration/kernel/fsm.py::ALLOWED_TRANSITIONS`, enforced by `kernel/guards.py::advance_phase`. The inspected edge carries no rule version, effective interval, evidence or side-effect class. `DebugService.get_run_workflow` and dashboard `WorkflowDagPanel` show an executed run. A candidate procedure and its current-rule consumer are missing from this path.

This narrows existing work on [bounded topology search](craft-02.md), [handoff replay](craft-03.md), [trace-induced method guards](precedent-01.md), `../operations-01.md` (recorded events versus rule paths), and `../operations-02.md` (dependency planning). The question here is whether a finite transition relation can generate an unobserved order while independently admitting each edge.

## Research and limits

Leemans, Fahland and van der Aalst give constructive discovery with sound, log-fitting models and conditions for recovering unseen behavior. Their guarantees depend on what the log reveals. Discovery can propose generalization, while current permission still needs its own source. [Constructive discovery of block-structured process models](https://www.vdaalst.com/publications/p719.pdf#page=1)

Declarative process models represent sets of sequences that meet stated constraints. Rovani et al. compare clinical guidelines with actual Isala hospital executions. Benevento et al. report that domain knowledge improved model accuracy on noisy, incomplete Italian hospital logs. These context-bound studies support combining observations with stated constraints. [Declarative process mining in healthcare](https://www.sciencedirect.com/science/article/abs/pii/S095741741500500X), [interactive process discovery in a healthcare case study](https://pubmed.ncbi.nlm.nih.gov/35504544/)

Nai et al. analyze Italian procurement records. The selected log contains 43,407 cases and 344,845 events, with 14.8 months mean duration. Cases with fewer than five events were excluded after expert review. Complaints averaged 31 months versus 14.7 months without complaints, yet the process maps showed no relevant control-flow difference. This operational evidence can expose timing and variant questions. That sample does not establish permission for other rules. [Process mining on a public procurement dataset](https://iris.unito.it/retrieve/handle/2318/2069052/1811310/548391_1_En_35_Chapter_Author.pdf#page=2)

PM4Py’s `inductive/algorithm.py::apply` projects logs to variants, runs an Inductive Miner and returns a folded, sorted `ProcessTree`. Its `footprints_petri_net.py` example mines a filtered receipt log, then runs footprint conformance and prints an anomalous trace. It checks logs against their discovered model. [PM4Py implementation](https://github.com/process-intelligence-solutions/pm4py/blob/release/pm4py/algo/discovery/inductive/algorithm.py#L57-L107), [matching OSS example](https://github.com/process-intelligence-solutions/pm4py/blob/release/examples/footprints_petri_net.py#L15-L43)

## Candidate contract and distinguishing replay

Store permission and observation separately. `permitted_current` may have zero historical instances when an exact current rule supports it. `forbidden_current` needs current rule evidence. `unknown` covers missing, stale, unresolved or conflicting authority. Trace frequency and duration can inform cost; they cannot promote unknown to permitted.

Search a bounded product state of workflow phase, obligation flags, evidence freshness, resource commitments, deadline and rule epoch. Prune forbidden transitions. Keep unknown edges as a frontier with the missing basis. Bind a candidate to the input digest, registry snapshot, rule ref/version and valid time, verifier provenance, edge statuses and unmet obligations.

In a synthetic case, current rule `R8`, effective June 1, allows eligibility review and a read-only capacity check in either order. Reservation requires a fresh positive eligibility result and current capacity. Historical traces show `intake → eligibility → capacity_read → reserve → approve → notice`. Search can propose `intake → capacity_read → eligibility → reserve → approve → notice`, a new order supported by `R8`. Without a current basis for `capacity_read → eligibility`, it stops at `unknown`. A route bound to old `R7` stays historical when `R8` replaces it. Stale `R7` cannot support current reservation or publication. If `R8` is unavailable, the order remains unresolved.

The negative trace is `intake → capacity_read(08:45) → reserve(slot A, 09:00) → eligibility=denied(10:00) → release(slot A, 10:20) → closed_ineligible`. It has the same endpoint as `intake → eligibility=denied(09:00) → closed_ineligible`, but violates `R8` and temporarily withholds a scarce slot. The invariant control is stale or missing eligibility. Both permitted read orders must stop at `review_required` and make no reservation. Renaming a case note must leave the route and disposition unchanged.

Compare the static workflow, trace-mined or generated candidates, and bounded search on sealed synthetic cases containing the unseen permitted order, unknown edge, equal-endpoint forbidden trace and `R7 → R8` update. Acceptance requires the search to find the permitted order, reject the negative trace, preserve the unknown frontier and pass stale-rule and no-op controls. Count proposal and verification cost. If an existing production consumer already resolves these edge refs and passes the same replay, the extension is unnecessary. No experiment was run.

## Boundary and pattern pass

PolicyOS may show a rule-scoped candidate route, its obligations and observed timing. The institution owns the rule, authorization and external acts. This proposal path is absent/unallocated. It has no admitted typed transition rule or candidate artifact, producer, bridge or successor consumer. Current verified permission records, a bounded product-state contract, persisted candidate output and a route for current-rule readback are missing prerequisites. The offline experiment has `surface_out_of_scope`. P01/P02 cover the capability chain, P05/P15 authority and candidate boundaries, P07/P08 rule and time replay, P10/P29 semantic adequacy and recomputation, P13 search cost, and P37/P38 predicate provenance and endpoint-proxy failure. The run-only `WorkflowDagPanel` does not close the candidate surface.
