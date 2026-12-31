# Subgroup rank uncertainty should route review, not name a winner

Candidate research. Source inspection only; no code, tests, or external experiments were run.

## Decision

For a fixed family of subgroup effects, use simultaneous rank confidence sets and a simultaneous top-τ candidate set. A point-ranked leader may be shown as an estimate, but cannot be called uniquely highest harm if the set includes other groups. The set routes review; it does not select policy or certify an effect. No joint posterior exists on the traced path, so call this confidence coverage, not credible probability.

This advances beyond `followup.md`'s TOPSIS alternative-set sensitivity and `interactions/charts-02.md`, `charts-06.md`, and `charts-09.md` on threshold meaning, cohort incidence, and display overflow: here the family is fixed and the question is simultaneous sampling uncertainty in subgroup rank.

## Confirmed path and missing link

`policy-engine/src/polisyos/scientist/policy_design/output.py::PolicyArtifactBuilder._build_subgroup_report` copies each cohort's first metric delta into `SubgroupImpactEntry.net_impact` and separates rows by direction. The entry has subgroup ID, label, direction, delta, and vulnerability, with no fixed rank family, support, covariance, or rank result. `TranslatorComplianceView.parseReport()` displays the harmful-group rows and candidate diagnostic with claim bases and findings; those diagnostic fields have no promotion or publication effect.

The typed HTE path is distinct: `HTEPointEstimate` is a mean over selected evaluation rows; `HTEIntervalOutcome` labels a qualified interval `native_mean_confidence_interval`. The producer retains per-row CATEs, while the persisted interval and `HTEOutcomeView` expose a selected-row mean and basis. Neither path supplies subgroup joint covariance or a simultaneous rank artifact. Completion needs a typed persisted rank result, producer, orchestration bridge, consumer, verification, and audience surface. This is a missing capability, not a failure of the existing diagnostic's stated purpose.

## Method and rival

The CRAN `csranks` 1.3.0 manual offers simultaneous rank confidence sets and a confidence set for possible top-τ identities from an estimate vector and covariance matrix. Its implementation forms simultaneous pairwise-difference intervals, then derives rank bounds from differences excluding zero. The simulation tests check output shape, types, requested indices, and bounds; comparison tests check nesting. They do not establish empirical coverage for PolicyOS HTE estimates. The package example and paper cover PISA estimates and rank-rank regressions, not causal subgroup ranking. ([manual](https://cran.r-project.org/web/packages/csranks/csranks.pdf#page=3), [implementation](https://rdrr.io/cran/csranks/src/R/ranks.R), [simulation test](https://rdrr.io/cran/csranks/src/tests/testthat/test_csranks_simul.R), [paper](https://arxiv.org/abs/2401.15205))

Mogstad et al. distinguish marginal from simultaneous rank intervals and τ-best identity sets. Their repeated-sampling coverage applies to the fixed comparison family; it is not a 95% probability that a row is truly top-ranked. Pointwise causal-forest inference does not give simultaneous subgroup-rank coverage. If the selected winner's effect is then claimed, winner-selection uncertainty is separate. ([Mogstad et al.](https://doi.org/10.1093/restud/rdad006), [Wager and Athey](https://doi.org/10.1080/01621459.2017.1319839), [Andrews, Kitagawa, and McCloskey](https://doi.org/10.1093/qje/qjad043))

A sortable point leaderboard with ordinary group error bars is the rival: compact, but it does not show which differences are distinguishable. Prefer an accessible static table showing the family and definitions, effect/unit, point rank, simultaneous rank set, top-τ membership, support, data time, inference/covariance status, and provenance. “Review possible top-harm set” opens one packet containing every possible top-1 group. Sorting changes display only. Preserve `partial`, `contested`, `stale`, `unsupported`, and disclosure-limited states. If covariance or support is unavailable, rank is unavailable. Do not silently omit disclosure-suppressed groups; if public membership cannot be disclosed, withhold the public rank set and count. An optional interval chart stays static and honors reduced motion.

## Distinguishing fixture

Use a frozen family with identical outcome, contrast, units, policy version, and time. Positive effect means more missed visits and thus more harm. For this illustrative fixture, stipulate independent estimates and diagonal covariance; disjoint subgroup labels alone would not establish independence. Known reference effects are Rural 1.5 pp, Language access 1.8 pp, Disability 0.5 pp, and Low income 0.0 pp.

| Group | Estimate ± SE (pp) | Point rank | Simultaneous 95% rank set |
|---|---:|---:|---:|
| Rural (n=24) | 3.8 ± 1.0 | 1 | 1–2 |
| Language access (n=240) | 1.8 ± 0.2 | 2 | 1–2 |
| Disability (n=200) | 0.5 ± 0.2 | 3 | 3–4 |
| Low income (n=420) | 0.0 ± 0.2 | 4 | 3–4 |

A conservative hand-check uses Bonferroni two-sided intervals for all six pairwise differences (critical value about 2.64). Rural versus Language crosses zero; each exceeds Disability and Low income. Thus top-1 candidates are `{Rural, Language access}`: the set contains the known reference winner though the point table names only Rural. Action: jointly review both; make no unique highest-harm claim. The values are illustrative, not `csranks` output. Lower only Language's estimate to 0.8 pp with the same SE and Rural separates, yielding `{Rural}` as top-1: a positive control.

For real estimates, calculate full covariance from the actual producer and sampling design, including shared nuisance fitting and cluster dependence even with disjoint membership. If covariance, support, or fixed-family membership is unavailable, retain point estimates as candidate-only and return rank unavailable. Row reordering or locale changes must preserve the set and action. Replay the persisted artifact through API and reader for stale, unsupported, and disclosure-limited cases; a screenshot is insufficient. This probe was not run.

## Pattern pass

P03 requires an audience-visible basis; P04 status composition; P05/P15 the authority firewall; P10 semantic tie/removal controls; P14 dependence truth; P19 stable aggregation scope. Missing labels: `producer_missing`, `artifact_missing`, `bridge_missing`, `consumer_missing`, `verification_missing`, `surface_missing`, `semantic_test_missing`. Acceptance: fixed-family simulation covers true top-τ under declared assumptions, membership is order-invariant, and rank fails closed when covariance, support, or disclosure eligibility is unestablished.
