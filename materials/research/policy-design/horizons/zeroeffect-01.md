# A near-zero estimate can still be too wide to establish equivalence

**Decision.** Treat a nonsignificant test against zero as inconclusive about practical equivalence. Use TOST only for a separate evidence question with a margin chosen before seeing the estimate. Route its result to an existing evidence or decision consumer. Do not make it a new job-admission rule or an automatic monitor closure.

## Confirmed PolicyOS path

`src/polisyos/runtime/quality/exploratory_monitoring.py:145::ExploratoryMonitoringPlan` fixes binary paired hypotheses and nonoverlapping look windows. `src/polisyos/runtime/quality/exploratory_monitoring.py:744::_paired_look` calls `evaluate_exploratory_family` with current and planned looks. `src/polisyos/scientist/feedback/exploratory.py:28::evaluate_exploratory_family` allocates a Bonferroni budget across every scheduled look × registered hypothesis and emits candidates, not equivalence results. A local integration test with four hypotheses and two looks gives an extreme signal raw p `1/2048`, adjusted q `1/256`, and `candidate_unverified`. Balanced fluctuations yield p `1` and no candidate. A missing preregistered pair is rejected (`tests/integration/runtime_quality/test_world_learning.py:165`; `tests/integration/runtime_quality/test_l11_exploratory_questions.py:357,400`). This is anomaly monitoring, not a small-effect test.

`src/polisyos/runtime/http/services/control/job_nl_admission.py:41::_resolve_nl_job_execution_intent` validates the admitted execution band. `src/polisyos/runtime/http/services/control/job_nl_admission.py:79::_candidate_simulation_is_current` replays candidate context under the worker lease. Neither computes an outcome contrast. `evaluation-01.md` already calls a −0.004 survey-contact interaction with SE 0.010 too imprecise to establish equivalence, but gives no prospective margin. `interactions/refute-00.md` requires estimates to align on outcome, population, comparator, and time.

## What TOST answers

Schuirmann’s 1987 comparison of the two one-sided tests is in average drug bioavailability. Lakens, Scheel, and Isager explain TOST against a smallest effect of interest in a psychology tutorial. Neither supplies a public-service threshold. The service owner must justify the bound before seeing results ([Schuirmann, *Journal of Pharmacokinetics and Biopharmaceutics*, 1987](https://pubmed.ncbi.nlm.nih.gov/3450848/); [Lakens et al., *Advances in Methods and Practices in Psychological Science*, 2018](https://www.psychologicalscience.org/journals/ampps/2515245918770963/)).

Take a hypothetical North Ward parking-renewal service. The choice is whether its licensing director consolidates a Saturday mobile desk into weekday appointments. Define Δ as the intention-to-treat difference in mean business days from complete eligible renewal request to first appointment offer, mobile minus weekday. The target is Ward requests during the first eight pilot weeks under one frozen policy and metric. The director owns the schedule and an estimated £18,000 annual mobile staffing and travel line. For this example, the director prospectively sets ±1 business day as the largest mean difference that would not itself trigger extra weekday capacity. If only a delay is harmful, use a one-sided noninferiority question. Mean equivalence does not establish tail safety, access for nonapplicants, or subgroup equity.

At α=.05, both TOST boundary nulls are rejected only if the 90% interval lies inside (−1,+1) days. These normal-approximation examples have the same near-zero estimate and both fail to reject Δ=0. They are synthetic calculations, not observed data or a PolicyOS run.

| Case | Estimate and 95% CI | Test of zero | 90% CI | TOST at ±1 day |
| --- | --- | --- | --- | --- |
| Narrow | +0.1, [−0.4,+0.6] days | p≈.695 | [−0.32,+0.52] | Pass, larger one-sided p≈.0002 |
| Wide | +0.1, [−2.0,+2.2] days | p≈.926 | [−1.66,+1.86] | Not established, larger p≈.20 |

`ttost_ind` in statsmodels 0.14.6 takes both bounds and supports Welch or pooled variance. Its docs warn vectorized endpoints get no multiplicity correction. `test_tost.py` checks unequal- and equal-variance cases. Reuse for offline analysis with t-test assumptions visible ([API](https://www.statsmodels.org/v0.14.6/generated/statsmodels.stats.weightstats.ttost_ind.html); [function source](https://github.com/statsmodels/statsmodels/blob/v0.14.6/statsmodels/stats/weightstats.py#L1234-L1306); [matching tests](https://github.com/statsmodels/statsmodels/blob/v0.14.6/statsmodels/stats/tests/test_tost.py#L379-L411)). Do not borrow the O2 finite paired-sign budget for TOST. Multiple outcomes or looks need their own frozen, controlled family.

## Competing paths and discriminator

A parallel `equivalence_gate` in job admission would make an analysis look like permission to run or close a policy. It risks collapsing “not significant,” “equivalent within margin,” and “too imprecise.” Prefer a separate analysis containing the signed estimand, oriented contrast, margin and rationale, policy and rule versions, denominator, assignment basis, outcome window, estimator, both one-sided results, and provenance. A reviewer or VOI consumer may use it to compare options. It cannot admit a job, close monitoring, or publish a no-effect claim by itself.

If 30% of appointment times are missing mainly for requests still waiting, keep those cases unresolved and withhold equivalence unless a defensible missing-data analysis stays inside the margin. Duplicate request IDs must not narrow the interval. Use a pre-assignment service-time measure as a negative control. A difference there prompts an allocation or measurement audit. Relabelling an arm with identical records must not change the estimate.

**Acceptance and falsifier.** Before outcomes are inspected, the authority binds one claim, margin, target, horizon, outcome, design, and multiplicity family. The analysis distinguishes the two synthetic cases. Missing denominators, stale rules, or contaminated identities limit it. A downstream reader shows both bounds and keeps the result candidate or review-required. The proposal fails if both p>.05 cases become “no effect,” if the wide interval passes TOST, or if removing denominator evidence leaves equivalence visible.

Pattern pass: P04/P05 keep statistical status and authority distinct. P07/P08 bind rule and time roles. P10/P35/P37 cover semantic adequacy, full denominator, and recomputed inputs. P14 prevents shared records from inflating support. P13 tests the cost of a parallel gate. No PolicyOS TOST capability is established. An addition still needs a producer, persisted artifact, bridge, consumer, verification, audit surface, and negative semantic test. Sources and local tests were inspected, not run.

**Practical consequence.** Reuse an existing evidence or VOI consumer and preserve the finite O2 monitor family. This recommendation is disproved if a current consumer already reads a content-bound TOST analysis, preserves missing or conflicting inputs, and exposes the scoped result without a new bridge.
