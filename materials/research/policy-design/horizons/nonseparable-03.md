# Fund shared research on joint portfolio value and capacity

## Decision

Should PolicyOS rank research by dossier, or fund a shared study across covered decisions and constraints? Reuse the decision-local measurement scorer, then add a bounded cross-dossier comparison when common data, beneficiaries, costs, or downstream capacity make values non-additive.

## Current path

`plan_evidence_acquisition` in `runtime/quality/acquisition_planner.py` binds a measurement report to one run, gap, strategy, objective, and target digest. Its reader reopens the source-bound experiment. `_rank_request` computes on-time probability times gross EVSI minus one comparable cost and checks access, units, deadline, cost ceiling, and whether a signal changes the choice. Existing tests cover a complementary pair and a sequential recheck within one decision.

The separate `PortfolioResourcePlan.assess` groups selected policy demands by resource and period. `execute_joint_portfolio_comparison` persists a candidate comparison and its reader recomputes it. Its integration test shows a 60-place demand against 50 places as exceeded by 10 while the native policy simulation remains feasible. The resource basis is `consumer_asserted`. This path checks policy feasibility after selection. It does not aggregate study costs and decision value across dossier runs. The cross-dossier bridge is `bridge_missing` in this inspected path, not a repository-wide absence finding.

Prior work in `interactions/returnloop-03.md` covers composite measurements within one decision, while [mutual-00.md](mutual-00.md) covers shared capacity between policy options. `followup.md` measured local budget-ledger snapshots. This case joins cross-dossier research spend to downstream feasibility.

## Real constraint and method

NHS England's Q4 2023/24 Cancer Drugs Fund report gives a £340 million annual envelope and 8,543 new patient notifications in that year. Since the 2016 redesign it reports 116 drugs across 279 indications. This is a real shared funding envelope, not evidence that its studies are allocated by EVSI. NICE's resource-impact manual says an annual impact above £20 million in any of the first three years triggers dialogue about arrangements. It is not a hard project cap. The manual separates first-five-year resource impact from lifetime cost-effectiveness and rejects netting costs and savings from mismatched periods. These are dated England records. Public aggregates omit confidential prices and local delivery capacity. [NHS England CDF update](https://www.england.nhs.uk/long-read/cancer-drugs-fund-activity-update-q4-2023-24/) · [NICE resource-impact process manual](https://www.nice.org.uk/Media/Default/About/what-we-do/Into-practice/assessing-resource-impact-process-manual-ta-hst.pdf#page=18)

Jackson et al. define EVSI for a specified study and show a transport-health model where shared relative-risk parameters inform several areas while area-specific exposure data informs one. Their model does not establish a funding rule or jurisdictional exchangeability. [Value-of-information guide, §§1–4](https://doi.org/10.1515/em-2021-0012). OR-Tools v9.12's `KnapsackSolver` sample passes profits, weights, and capacities to `init` and `solve`. Its `SolveTwoDimensions` test expects an optimum of 30. This is an exact budget optimizer when values add. It does not calculate EVSI or model overlapping decisions. [v9.12 sample](https://github.com/google/or-tools/blob/v9.12/ortools/algorithms/samples/knapsack.py) · [v9.12 test](https://github.com/google/or-tools/blob/v9.12/ortools/algorithms/knapsack_solver_test.cc#L395-L407)

## Exact finite example

All values are synthetic decision-value units and study costs use that scale. Each dossier has a high or low state with probability one half. Status quo loss is 8 in either state. An intervention loses 0 in the high state and 16 in the low state, so the current tie-break keeps status quo. A survey has 0.75 sensitivity and specificity. A positive signal has probability 0.5 and posterior high-state probability 0.75, lowering expected loss from 8 to 4. A negative signal leaves status quo preferred. Each singleton EVSI is 2.

| Acquisition | Research cost | Gross joint EVSI | Net at budget 2 |
| --- | ---: | ---: | ---: |
| A's survey alone | 1.5 | 2 | 0.5 |
| B's survey alone | 1.5 | 2 | 0.5 |
| Shared batch returning both signals | 2 | 3 | 1 |

Assume independent dossier states and survey errors. Both interventions need the same one-slot service pool. At most one positive branch can be acted on. The chance of at least one positive is 0.75, and one action saves 4, giving joint EVSI 3 instead of the singleton sum 4. Two standalone purchases cost 3, above the research cap. The shared batch is the best feasible candidate. As a negative control, change only the service pool to one slot per dossier. Joint EVSI becomes 4. If B's result is stale or outside its scope, leave B's benefit unresolved and return partial.

## Recommendation and falsifier

Keep each `MeasurementExperiment`. Add a candidate portfolio artifact binding the covered-dossier set, shared-study lineage and reuse scope, decision rules and authorized value units, signal laws and delivery times, one-time costs, and owner/time-specific capacities. Recompute expected loss over the joint state and admissible policy set for each feasible study subset. For small portfolios, exhaustive subset enumeration is the oracle. Use knapsack optimization only after additivity and capacity rows are established. Charge a reused study once, preserve shared evidence lineage, and count overlapping beneficiary outcomes once under an explicit denominator. Unknown capacity, stale evidence, incompatible scopes, or incomparable value units yield a partial or not-established candidate. The output stays recommendation-only. The authorized fund owner decides whether to allocate.

Replay the example against exact enumeration, then change only capacity identity. The result must move from 3 to 4. Remove B's signal binding and verify only B's supported contribution disappears. Keep the current flow if representative cases have independent studies, disjoint outcomes, and independent capacities and exact enumeration matches the singleton sum. These checks are proposed and unrun.

Pattern pass: P02 bridge, P14 shared lineage, P17/P21 cross-effects and capacity, P20 authorized values, P05/P37 authority and capacity provenance, P10 semantic adequacy, P13 bounded complexity.
