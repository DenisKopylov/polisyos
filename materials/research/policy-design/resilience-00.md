# Resilience synthesis — shared constraints, local service, partial recovery

*Candidate research synthesis. Five case studies use official records on Colorado River operations, Nottingham heat, Northern rail service, Carillion liquidation, and Indian foodgrain stocks. The detailed evidence, limits, and citations are in [water](resilience-01.md), [district heat](resilience-02.md), [rail](resilience-03.md), [shared supplier failure](resilience-04.md), and [food stocks](resilience-05.md). This purposive set generates product questions. It does not estimate how common the failures are.*

## What the cases show

A large total can coexist with an important local shortfall. The 2022 Colorado River package conserved water in one reservoir, reduced releases from another, and distributed shortage reductions under distinct rules. A reservoir elevation also constrained turbine operation and exposed particular drinking-water systems. In Nottingham, recoverable heat is bounded by temperature, plant condition, pipe capacity, contractual terms, and the bills paid by the people connected. At Northern, a 6% reduction in daily trains hid the loss of all Lakes Line train service for weeks. For Carillion, one parent insolvency flowed through direct contracts, subcontracting, PFI arrangements, joint ventures, and different recovery acts. In India's central food pool, a high combined tonnage was mostly rice while wheat sat close to its own floor. Release, dispatch, transfer, and receipt each described a different stage.

| Failure mode | Misleading shortcut | Necessary distinction |
|---|---|---|
| One shared physical system | Sum inventory or capacity across a basin or network | Resource identity, quality, location, period, and linked flows |
| A service interruption | Total cancelled services or “continuity” across the estate | Each population, route, endpoint, minimum, fallback, and verified restoration |
| A provider event | One supplier status and one dependency count | Legal entity and contract relation, affected service, step-in right, replacement capacity, and its issuer |
| A reserve rule | Published floor or aggregate stock | Commodity and grade, depot, ageing, usable stock, commitment, arrival and last-mile receipt |
| A long transition | Nameplate replacement source or a multi-decade service term | Physical compatibility, staged installation, actual operating level, customer cost, and enforceable exit |

These differences call for common information that any policy case can preserve. A policy demand points to a specific resource and owner. Its amount carries units, place and time. A flow or failure identifies the affected resources and downstream services. An external institution's legal act remains separate from a forecast, a model result, or an observed service. Each conclusion names the people, time period and outcome that its evidence covers. A common representation allows unusual combinations of industries without creating a catalogue of fixed policy types.

## The current owners are useful starting points

The portfolio resource plan in [ir/loading/portfolio.py](../../../policy-engine/src/polisyos/ir/loading/portfolio.py#L284) already binds a resource reference and owner to a dimension, capacity and period convention. Its demands attach policy IDs, a resource, a population, a period range and evidence references. Assessment checks declared coverage and arithmetic. It deliberately describes a candidate schedule. It does not prove that the plan enumerated every real-world resource, that capacity was institutionally authorized, or that it became delivered service.

The [stock-flow Foundry method](../../../policy-engine/src/polisyos/foundry/methods/catalog/simulation/dynamics.py#L370) executes a deterministic linear flow matrix over stocks. Its documentation warns that strongly nonlinear feedback requires explicit encoding. [ResourceLP](../../../policy-engine/src/polisyos/foundry/methods/catalog/optimization/lp.py#L70) allocates against linear constraints. Those tools can make a small, bounded model. Thresholds, operating rules, asset networks, competition among user groups, and long feedback may need a more detailed method.

Policy composition and whole-program joint simulation already exist in different owners. The [PolicyGrammarCompiler](../../../policy-engine/src/polisyos/policy_grammar/_impl/compiler.py#L626) persists separate part cases, can check a resource plan, and marks the program candidate_unverified while its own joint constraint, effect and authority limitations remain. PolicyOS also has a real N5 trajectory-simulation path. The cross-owner manifest-to-N5 binding needs a test before domain information can be treated as part of an ordinary whole-program run. Preserve this useful counterexample when describing gaps. Do not describe PolicyOS as having no simulation.

The evidence and dependency layer offers further reuse. [ClaimRecord](../../../policy-engine/src/polisyos/scientist/evidence/claims/models.py#L446), [ClaimLifecycleEvent](../../../policy-engine/src/polisyos/scientist/evidence/claims/lifecycle.py#L24), and the CAS [DependencyEdge](../../../policy-engine/src/polisyos/core/artifacts/graph.py#L28) can bind and invalidate artifacts. The Carillion study demonstrates the distinction between those artifact links and a semantic dependency such as “this hospital project relies on this legal contractor under this step-in clause.” A graph of file inputs by itself cannot establish the extent or meaning of those relations. A domain producer and consumer have not been established for the example supply, heat, rail or stock services.

## Recommended direction and alternatives

Extend existing owners in a sequence. First connect a compiled program, its declared shared resources, its already-available joint-simulation input, and its downstream claim reader. Preserve the provenance, version, time role, and limitations at every hop. Next add a small set of domain-neutral relation and state descriptions only if a real integration case needs them. Keep units, location, time, source, and responsible authority explicit. Allow a resource to affect several claims and a later event to affect only the related claims. Give exceptional dynamics a typed adapter to a separately validated Foundry method with exact small controls.

Compare that direction against three alternatives. A flat score or aggregate count loses service floors and local harm. Fixed domain templates preserve a few familiar practices and constrain the universal design grammar. A large all-purpose simulator becomes hard to calibrate and review, while success of a solver still supplies no evidence that its input source, right, or predicted effect was admissible. Adopt a particular outside engine only when a matched experiment identifies a performance or method gap and a small exact control can check it.

The least costly deciding experiment is a compact paired suite.

1. Give two rail or heat states the same total nominal capacity. Change only the route, service endpoint, or source compatibility. The affected claims must differ while unrelated claims retain their previous result.
2. Give a water or grain plan the same aggregate volume. Change only quality, location, arrival time, or user dependency. Check whether a threshold crosses and whether a claim remains supported by a usable stock or continuous service.
3. Inject one provider failure. Provide a verified transfer for one programme and none for a second. The first follows its bounded recovery path. The second reopens for review. A third programme with no resolved dependency stays unchanged.
4. Change the record linking an observed state to its source or the instrument version. Replay should identify inputs to refresh and preserve prior signed history. Remove shared-resource or recovery evidence as a negative control. A completion message cannot close the public claim.

Measure candidate calculations, independent empirical checks, open obligations, consumer-visible status, and work cost separately. Treat return to service as new evidence. Keep a timeline of forecast, authorized action, actual delivery and recipient-level observation.

## Pattern pass and research limits

Relevant risks are P02 and P12 at producer-to-consumer wiring, P04 and P05 at status and authority boundaries, P07 and P08 for rule and time replay, P10 and P21 for semantic and capacity adequacy, P14 for genuinely independent corroboration, P17 and P24 for shared-resource and feedback effects, and P29/P32/P33/P38 for binding, removal controls and proxy checks. Candidate domain producers for water delivery, heat compatibility and tariff, rail service capacity, and food lots were not established in these bounded source inspections. Keep those paths producer_missing or absent/unallocated according to the actual contract and owner appointed. Existing claims, artifacts, arithmetic, simulation, and lifecycle code remain evidence for an integration-first path.

Practical consequence: connect typed programme composition and the existing joint-simulation and evidence readers, then test one real dependency through an affected and an unaffected claim.

Disconfirming observation: a normal PolicyOS route that already binds these exact resource and service conditions, source-authorized rules, loss and recovery events, and recipient outcomes, and passes the paired removal controls under matched measurement cost, would remove the need for the proposed relation work.
