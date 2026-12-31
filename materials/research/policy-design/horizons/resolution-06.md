# Transport before abstraction when local care modifies the effect

Candidate research. No experiment was run.

## Decision and scope

For a one-year Head Start access offer to eligible first-time 3-year-old applicants, with spring 2003 receptive-vocabulary score as the outcome, should an institution reuse a macro effect after moving the source result to a new local care market? Require a query-bound transport and abstraction relation. If the target modifier distribution or conditional response basis is missing, retain a limited target-specific range or request evidence. A source average alone does not settle the new institution’s effect.

Scope pass. The parent collection’s `resolution-01.md` covers query-scoped scale transfer, and `resolution-04.md` covers proxy and measurement-version drift. Community and version cases cover action-preserving quotients, policy-altered ties, and saturation. The synthesis and follow-up favor reuse and consumer checks. This case isolates whether institution transport commutes with a macro map that drops an effect modifier. See this collection’s [resolution-01](resolution-01.md) and [resolution-02](resolution-02.md) on source-receptor and route-response fidelity.

## Observed evidence and limits

The Head Start Impact Study randomized 4,667 eligible applicants across 383 oversubscribed centers. Controls could use other community services, and about 60 percent used other care or early education during year one. The assignment contrast is access versus local alternatives. [ACF, Head Start Impact Study Final Report](https://acf.gov/sites/default/files/documents/opre/executive_summary_final_508.pdf#page=6)

A reanalysis found substantial across-center variation in care arrangements and assignment effects. The PPVT receptive-vocabulary ITT mean was 0.14 SD, with cross-site SD 0.12. Its authors caution that site error and true heterogeneity cannot be separated without stronger assumptions. [Morris et al., AERA Open](https://doi.org/10.1177/2332858418769287) Feller et al. estimated a positive short-term vocabulary effect for compliers whose no-offer alternative was home care, with no meaningful effect for those whose alternative was center care. Care type is counterfactual for treated children, so this depends on principal-stratum assumptions. [Feller et al., Annals of Applied Statistics](https://www.imstat.org/publications/aoas/aoas_10_3/AOAS_10_3.pdf#page=18) Both analyses use the same HSIS lineage under P14.

## Noncommuting example

Toy values, not HSIS estimates. Hold offer, cohort, PPVT scale, and follow-up fixed. Let `M` be the no-offer alternative, home-based or another center. Suppose source conditional effects are `+0.30 SD` and `0.00 SD`, respectively. At a 50/50 source mix the macro mean is `+0.15 SD`. Two target institutions each have 100 eligible applicants, 50 percent offered access, and the same macro record with `M` omitted. Target home-care shares of 0.8 and 0.2 yield `+0.24 SD` and `+0.06 SD` after conditional transport. Abstracting first gives `+0.15 SD` for both. The assignment share remains 0.5 as an unaffected-node control.

If target `P*(M)` is unavailable, the fixture gives only `[0.00, +0.30] SD`, conditional on known source effects. This is not an empirical HSIS bound. Missing source support or conditional response evidence removes the point calculation. A control-arm site share describes local alternatives but does not reveal a treated child’s counterfactual care type.

## Existing PolicyOS path

`resolve_transport.py::RunTransportabilityNode.execute` resolves graph, contexts, and query, then persists a `TransportabilityResult` and updated report. `transportability_required_pass.py::_resolve_direct_transport_result` reads it. `decision_packet/causal_sections.py::_build_transportability_summary` projects status, formula, trace, and data gaps. The result binds query, source graph digest, contexts, selection-diagram reference, and required target data. It has no abstraction-certificate reference or target modifier distribution.

The separate exact-abstraction producer, `verify_finite_state_exact_abstraction`, requires full variable coverage, matching mapped parent structure, and equal micro conditionals within each macro context. It emits caller-supplied query labels. `RunABMConsistencyCheckNode` persists the certificate. `strategic.py::_certificate_supports_transfer_scope` consumes it for strategic scope, without a transport result or target weights. `JointSimulationRequest` has no certificate input. The transport-to-abstraction join is `bridge_missing`; its commutation control is `semantic_test_missing`.

## Recommendation and discriminator

Two approaches compete. Selection graphs derive a target formula from invariant mechanisms. Pearl and Bareinboim show that this depends on where institutional differences occur. [External Validity](https://doi.org/10.1214/14-STS486) In `causalrl`, `identify_transport` routes c-factors by declared selection variables and reports a hedge when no source can supply one. Its matching LA-to-NYC test checks formula strings, not data, overlap, or graph correctness. The code calls this sound c-factor routing, not complete sID. [Function at pinned v3.1.0](https://github.com/raphaelrrcoelho/causalrl/blob/49b1522912c95d1cc6d1d22656b90b90370cca2e/src/causalrl/transport/identify.py#L806-L843) · [test at same commit](https://github.com/raphaelrrcoelho/causalrl/blob/49b1522912c95d1cc6d1d22656b90b90370cca2e/tests/test_literature_classics.py#L876-L886)

Inverse-odds weighting can standardize measured modifiers to a named target under conditional exchangeability and positivity. It cannot repair a dropped or latent modifier. Missing support changes the target to a common-support population. Missing target weights or response evidence calls for bounds or new data. [Westreich et al., inverse-odds transport](https://pmc.ncbi.nlm.nih.gov/articles/PMC5860052/)

Reuse PolicyOS’s transport and exact-abstraction owners. Bind source and target modifier distributions, response basis, context and time, intervention family, outcome, and certificate to one query. Admit the macro result only when the map preserves conditional effects over target-supported strata. Keep `partially_identified`, `bounded_non_identified`, or `unsupported` when support is incomplete. The target-share replay must change the result while offer share and outcome definition stay fixed. This finding is falsified if an existing consumer reads that exact certificate and target distribution and passes the replay. Method status remains candidate evidence. A local transport-legal-basis integration test leaves transport effect authority `not_established` and publication authority blocked. Institutions retain authority over care provision and population records. Patterns P02, P05, P08, P10, P14, P19, P32, P37, and P38 apply.
