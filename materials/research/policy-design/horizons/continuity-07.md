# Team cuts should be measured by reopening typed witnesses

*Candidate research. No product test or live service run was performed.*

## Decision

For one scoped decision basis, should PolicyOS report the smallest set of owner teams whose loss prevents a cold reader from reconstructing it? Extend the persisted-artifact read path with a portable typed witness cover and independent reopen. It can expose a support deficit and owner dependencies. It cannot authorize a recommendation or publication. Model output stays candidate evidence until a grounded producer and actual consumer validate it. Hidden model reasoning is not a witness.

Earlier notes examine handoff and computation. This case traces durable source, retention, verifier, and consumer dependencies.

## Confirmed local path

`policy-engine/src/polisyos/runtime/http/services/artifact_inspector.py::_decision_packet_causal_projection` (1030–1120) is an actual decision-packet consumer. It binds one `artifact.causal_report_ref` manifest input to the packet’s `report_ref`, checks access, opens the selected manifest and payload, calls `load_causal_effect_report`, and compares offered fields with the reopened report. Read errors or mismatches yield `not_established`.

`test_decision_packet_causal_preview_binds_the_selected_report` in `policy-engine/tests/unit/runtime/http/test_artifact_inspector_service.py` (687–710) withholds source or method-result access and asserts the causal projection is absent. It simulates access refusal, not physical CAS loss. This is a real fail-closed consumer. Alternate stores, verifiers, and owners were not fully mapped. The proposed cross-route witness-cover capability is `absent/unallocated` in this inspected scope. A hash cannot restore missing bytes. This reader returns `not_established`.

## Evidence and comparison

W3C PROV-DM names entities, activities, agents, derivations, time, and bundles ([Recommendation, §5](https://www.w3.org/TR/prov-dm/)). OpenLineage names jobs, runs, datasets, and lifecycle events, requiring START plus a terminal event ([“Core Lineage Model”](https://github.com/OpenLineage/OpenLineage/blob/main/spec/OpenLineage.md#core-lineage-model)). Both help describe execution and provenance. The sample carries dataset identity, not decision bytes or authority.

NetworkX 3.5’s `minimum_st_node_cut` returns a smallest separating node set ([implementation](https://github.com/networkx/networkx/blob/networkx-3.5/networkx/algorithms/connectivity/cuts.py#L153-L258)). Its matching test asserts `{6, 7}` for a local cut, checks a global cut has size 2, removes it, and asserts disconnection ([test](https://github.com/networkx/networkx/blob/networkx-3.5/networkx/algorithms/connectivity/tests/test_cuts.py#L79-L87)). The algorithm is useful after the graph and owner groupings are established. It cannot decide admissibility, source independence, or AND/OR completeness.

NARA OIG reported roughly 4,000 records recovered during a 2012 facility decommissioning, while finding a claimed “100 percent” audit had omitted an employee later found to have misfiled records and that clean audits had no retained documentation ([Management Letter 12-18, p. 2](https://www.archives.gov/files/oig/pdf/2012/mgmt-letter-12-18.pdf#page=2)). In 2024 NARA accepted that DoD OIG could not determine the volume of lost email records and lacked technical means to recover them ([UD-2024-0075, p. 2](https://www.archives.gov/files/records-mgmt/resources/ud-2024-0075-dod-oig-open.pdf#page=2)). GAO-11-15 describes preservation constraints from volume, finite resources, and electronic-record technology ([p. 31](https://www.gao.gov/assets/gao-11-15.pdf#page=35)). These US records do not estimate PolicyOS failure rates.

## Recommendation and exact small case

Transcript copies add narrative but share source, rule, and storage failures, and do not identify independent verification. A typed cover should bind claim and audience, source bytes or durable locator, issuer and scope, rule/schema version, time roles, producer, verifier build/result, and consumer readback. Use the existing CAS manifests and reader.

Keep required obligations conjunctive and genuine witness alternatives disjunctive:

`scope ∧ pinned rule/time ∧ consumer read ∧ [(source A ∧ retention A ∧ verifier A) ∨ (source B ∧ retention B ∧ verifier B)]`

Name shared source, storage, rule, verifier, scope, and reader dependencies. A same-archive sibling is not an independent route.

For an exact bounded graph, hold scope, pinned rule, and cold-reader contract available. Route A and route B pass through separate owner teams. Team A owns a source, sibling copy in the same archive, and verifier. Team B owns separate source, archive, and verifier. Group each team’s artifacts into one failure vertex. The only internal nodes are A and B, so the minimum team cut is `{A, B}`, size 2. Removing either alone leaves a route; removing both destroys every path. If both routes share one verifier or archive team, that common team is a size-1 cut.

`{A}` is an inclusion-minimal cut on an A-only slice, not on the two-route graph. The size-2 result is exact only for the complete named toy graph. A product minimum requires a complete bounded denominator of source, retention, verifier, and reader paths. Unmapped backups or owners leave the broader minimum unknown. I did not run NetworkX locally because the package is unavailable. The toy result follows from its enumerated graph.

## Deciding experiment and boundary

Compare transcript replication and witness-cover reopen at equal storage and review budgets, using the ordinary producer and persisted reader with a fresh session and no transcript. Remove A, then B, then both. One surviving route should still reopen; removal of both should yield `not_established`. Replace A’s primary bytes with its same-store sibling and keep the cut at 2. Add an independent third route and require the cut to increase. Replay evidence pinned to rule v3 after a later v4 effective date. Historical replay should name v3 while the current projection reports its freshness limitation. A hash without payload bytes must not preserve `reconciled`. Experiment not run.

The negative control is the same-store duplicate. If it increases independence or changes the decision, the owner/lineage grouping is wrong. Falsify the proposal if a current consumer already resolves every selected byte, exact rule/time, verifier, and downstream read from a complete denominator, or if team removal leaves no consumer-relevant distinction.

Relevant patterns are P02/P03 (bridge and surface), P05/P15 (authority and LLM candidates), P07/P08 (rule and time), P10/P29 (recomputation), P14 (dependence), P35 (denominator), and P37/P38 (predicate and property-level cuts). Report `local cut`, `bounded minimum`, or `unknown broader graph` with its denominator and reopened consumer result. A cut grants no promotion authority.
