# Shared and independent stage draws have different factorial support

## Decision

One approach trusts a balanced observed table and cell-means rank. The other retains the actual joint assignment law. Choose the latter for checking unit-level treatment support and the variance method. Identical stage marginals and the same realized table can still arise from different randomization distributions.

## Closest PolicyOS path

`StudyRegistration` in `policy-engine/src/polisyos/runtime/quality/study_protocol.py` persists `StudyAssignment(unit_id, group, arm)` per unit. `_evaluate` and `_window` replay a preassigned treatment-versus-comparison outcome contrast. `StudyExposureUnit` separately records `received`, `not_received`, or `unknown` and receipt time. Registration has no stage identities, allocation probabilities, coupling rule, or joint support. `NetworkAIPWEstimator` in `policy-engine/src/polisyos/foundry/methods/catalog/causal/interference/api.py` takes one binary treatment, outcome, adjacency matrix, and covariates. `_run_network_aipw` derives one exposure mapping. Neither path is a two-stage factorial randomization estimator.

For this split-plot profile the scoped gaps are `artifact_missing` for the complete assignment law and `bridge_missing` from that law to a factorial estimator, with `semantic_test_missing` for the support distinction. This is not a claim that the registered study or interference routes are absent.

## Research and operational precedent

Zhao and Ding define a 2×2 split-plot law as complete randomization of A across whole plots, followed by stratified complete randomization of B within each whole plot. Their §2.2 fixes at least two units at each B level per whole plot, and their finite-sample variance decomposition has separate stage-I and stage-II terms. The four-town oracle below has one unit at each B level per town, so it proves a support property only. It does not meet that paper’s condition for applying its estimator or uncertainty result. [Zhao and Ding, *Reconciling design-based and model-based causal inferences for split-plot experiments*](https://arxiv.org/abs/2105.01184)

The IQuaD trial assigned oral-hygiene advice to practices by minimization on staffing and practice size, then assigned patients to periodontal-treatment frequency by central minimization on patient covariates. The report documents both allocation units and balancing rules, but does not establish an independent product law. [IQuaD trial methods](https://www.ncbi.nlm.nih.gov/books/NBK512974/)

`randomizr::cluster_ra` documents fixed-count complete cluster randomization by default and independent cluster assignment with `simple = TRUE`. Its matching test checks cluster consistency and fixed `m_each` counts. Neither specifies coupling between two stages. [`cluster_ra` source](https://github.com/DeclareDesign/randomizr/blob/main/R/cluster_ra.R#L638-L663) · [matching test](https://github.com/DeclareDesign/randomizr/blob/main/tests/testthat/test-cluster_ra.R#L396-L475)

## Four-town oracle

Let A choose exactly two of four towns. Let S choose exactly two towns where B goes to the first household. In every other town B goes to the second household. The shared law sets S=A, so its support has six complete assignments. The independent law draws A and S as separate uniform two-town subsets, so its support has 36 ordered pairs. Both laws give each town marginal inclusion probability 1/2 for A and for S. The realized table A=S={1,2} is possible under both and has two units in each of the four A×B cells. Its probability is 1/6 under the shared law and 1/36 under the independent law.

The unit-level support differs. Under the shared law a fixed first household can receive only (A,B)=(1,1) or (0,0). Its second household can receive only (1,0) or (0,1). Under the independent law each fixed household has all four combinations with probability 1/4. Thus four nonempty observed cells do not establish positivity for each unit. The cell-means matrix `[1,A,B,A×B]` has rank four in either realized table. If first-household position P is also included, the shared table has `P = 1 − A − B + 2AB`, so the five-column matrix has rank four. An independent draw with one town in A∩S gives rank five. Draws with zero or two overlap towns remain rank four. A rank check on the observed cells alone does not recover the assignment law.

For a numerical discriminator, set potential outcomes to `Y(a,b,p)=a+2b+4ab+3p`, where p=1 for the first household. The true unit-average interaction is 4 because the position effect cancels within each treatment contrast. The pooled observed cell contrast `Y11−Y10−Y01+Y00` is 10 whenever S=A: the four cells contain different positions. Under independent draws, the contrast is −2, 4, or 10 when `|A∩S|` is 0, 1, or 2, with probabilities 1/6, 2/3, and 1/6. Its design expectation is 4. The same realized diagonal table therefore has the same observed contrast under both laws, while the law-level distribution and unit support differ. Pooling positions under shared assignment assumes no position effect or exchangeability across household positions.

## Recommendation and discriminator

Extend study registration for this profile by binding stage identities, town and household units, fixed counts, coupling rule, joint support and probabilities, and provenance/time. If an allocation log records A but omits whether S was coupled, the realized diagonal table leaves both laws possible and the factorial claim limited. Keep assigned-effect and received-effect questions separate. Receipts cannot repair an unknown assignment mechanism. PolicyOS can hold a candidate analysis. Study owners remain responsible for assignment, delivery, outcomes, and external causal claims.

The proposed small semantic test enumerates all six and 36 assignments, verifies the support and rank results above, and recomputes the contrast distribution. Its unchanged control removes the `3p` position term. The contrast must then stay at 4 under both laws. This is hand-derived and proposed, not run. It is falsified if an existing consumer already binds the complete stage law, verifies per-unit support, and returns the same correct design-based result after the law is changed while the observed table is held fixed.

Pattern pass: P02/P10/P19/P35/P37/P38 cover the law-to-estimator bridge, household-versus-town denominator, complete assignment set, predicate provenance, and rank-as-proxy risk. P04/P05/P08 keep support, authority purpose, and time roles distinct. No product tests or experiments were run.
