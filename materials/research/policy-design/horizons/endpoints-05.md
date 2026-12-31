# Groupwise costs need draw-linked net benefit

## Decision

Should a policy option be ranked with one conservative minimum effect and pooled cost, or with group-level effects and costs under joint constraints? Recommend groupwise draws. Re-score the same aligned outcomes when only the decision loss changes. Keep costs, effects, opportunity cost and capacity visible as separate dimensions. Group authority and legitimacy remain with the sibling workstream.

## Evidence and calculation

The REACT randomized trial economic report gives a public within-trial subgroup example for older adults with mobility limitations. SPPB 4–7 has mean intervention-versus-control cost change about +£686 (£4,842.42 − £4,156.20) and QALY change +0.027. SPPB 8–9 has cost change about −£480 (£3,291.05 − £3,771.44) and QALY change +0.051. The report gives an ICER of £25,008 for the first subgroup and calls the intervention dominant for the second. Every subgroup includes the same £621.83 intervention cost. The table omits group-specific intervals and an interaction test, which limits precision and transport claims. [REACT within-trial economic evaluation, Table 39](https://www.ncbi.nlm.nih.gov/books/NBK588025/)

At £20,000 per QALY, rounded inputs imply net benefit of about £540 − £686 = −£146 for SPPB 4–7 and £1,020 + £480 = £1,500 for SPPB 8–9. Replacing the second group’s effect with the common minimum 0.027 yields £1,020. A hypothetical option at £1,200 would now outrank REACT for SPPB 8–9, despite the group-specific calculation favoring REACT. This is a contrast using rounded figures, not a new REACT conclusion.

`hesim` v0.5.8 `cea_pw.default()` carries sample, strategy and group keys through incremental cost/effect calculations and returns groupwise curves and net-benefit summaries. Its matching test reconstructs group-specific increments and verifies mean `ie * k - ic`. The tutorial demonstrates subgroup PSA output. The package demonstrates reusable computation, while REACT supplies separate empirical evidence. A shared budget still needs a joint calculation over the same draws. [hesim v0.5.8 `cea_pw.default()`](https://github.com/hesim-dev/hesim/blob/v0.5.8/R/cea.R#L1457-L1516), [matching groupwise test](https://github.com/hesim-dev/hesim/blob/v0.5.8/tests/testthat/test-cea.R#L1222-L1309), [subgroup model example](https://hesim-dev.github.io/hesim/articles/markov-inhomogeneous-cohort.html#subgroup-analysis)

## Current PolicyOS path

`ir/analytics/welfare.py :: WelfareBundle` stores `subgroup_welfare` as `dict[str, float]` plus a sample-bundle reference. `WelfareSampleBundle` carries overall and component draws. The producer `simulate/welfare_node.py :: _persist_welfare_run` computes subgroup values from a point total vector. `welfare_reports.py :: _persist_welfare_mc_samples` labels component draws with response labels and persists aggregate samples. The decision packet consumer projects scalar subgroup values and the sample reference without resolving group-keyed costs and effects for a shared constraint. `foundry/welfare/frontier_emitter.py :: emit_welfare_frontier` retains multiple objective values, but they are point values. In this inspected path, group draw records are `artifact_missing` and a joint constraint reader is `consumer_missing`.

`distributional_analysis_subgroups.py :: _aligned_geography_subgroups` already skips and warns when employer IDs do not align, rather than joining by row position. The covariance sampler also tests paired rows, while classifying joint identity as `declared_non_authoritative`. Reuse this alignment discipline and bind group draws to verified identity before stronger claims.

## Recommendation and boundary

The competing approaches are separate models without shared draw identity and one pooled effect/cost. Separate models complicate comparison. Pooling loses incidence and can reverse rankings. Extend the current welfare artifact with group IDs, denominators, paired incremental cost/effect draws, source/time scope and a shared-constraint reference. Emit a candidate frontier with group net benefits and joint feasibility by draw. Changing only `k`, risk treatment or an authorized loss schedule can reuse outcomes when intervention, comparator, groups, measurement and period remain stable. New delivery mechanisms, group definitions, cost incidence or effect modifiers require corresponding evidence. Binding budgets need aligned joint draws because multiplying groupwise probabilities discards correlation.

Inputs include group denominators, matched policy/comparator outcomes and costs, population weights, cost perspective/vintage, opportunity-cost basis, common draws and the budget record. A stale group count or unavailable cost leaves that row unresolved and the joint result limited. The Green Book calls for group-specific costs and benefits when distributional effects are significant and for weighted estimates alongside unweighted results. Authorized decision-makers set social weights and institutions bind budgets. PolicyOS exposes candidate calculations with limitations, and publication requires an authorized claim. [HM Treasury, Green Book 2026, Chapter 7](https://www.gov.uk/government/publications/the-green-book--2/the-green-book-2026)

The pattern pass covers P10 group semantics, P14 evidence independence, P20 sourced weights, P37/P38 verified predicates and negative controls, and P13 reuse of the welfare owner. Acceptance requires content-bound group draws reaching the consumer, with group outcomes stable under weight-only changes and joint feasibility responsive to constraint or pairing changes.

## Distinguishing experiment

Hold group marginals fixed and reverse only their cross-group draw pairing. Group means and curves should stay fixed while shared-budget feasibility may change. As a negative control, change only the authorized value per QALY. Costs, effects and headroom must stay fixed while rankings may move. Falsify the recommendation if the ordinary consumer already resolves shared-identity group draws and joint constraints, or if common-minimum effects preserve all rankings across the declared loss range. These experiments were not run.
