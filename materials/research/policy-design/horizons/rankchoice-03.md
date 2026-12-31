# Rank choice 03: Expose the fairness tradeoff before choosing a threshold

## Decision

When base rates differ, fairness criteria can conflict. Do not let one metric choose by default. Compare feasible thresholds with complete denominators and matured outcomes. An institution must supply the priority mandate. Without one, mark high impact recommendations `review_required` and show alternatives. This is a governance proposal, not a legal norm.

## Exact conflict and a small case

Kleinberg et al.'s Theorem 1.1 says group calibration, positive class balance, and negative class balance coexist only with equal base rates or perfect prediction. It applies to calibrated risk scores and sets no priority. Chouldechova relates prevalence, PPV, FPR, and FNR at one threshold. With unequal prevalence, equal PPV excludes equal TPR and FPR when both rates are positive and predicted positives are nonempty. The degenerate `PPV=1`, `FPR=0` case is exempt. Not every criterion pair conflicts. [Kleinberg et al. (2017), Theorem 1.1](https://arxiv.org/abs/1609.05807), [Chouldechova (2017), §2.3](https://arxiv.org/abs/1703.00056)

Each synthetic group has 200 people and a fully observed horizon.

| Candidate | Group | N+ | N− | TP | FN | FP | TN | TPR | FPR | PPV |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Equalized odds | A | 100 | 100 | 60 | 40 | 20 | 80 | 0.60 | 0.20 | 0.750 |
| Equalized odds | B | 40 | 160 | 24 | 16 | 32 | 128 | 0.60 | 0.20 | 0.429 |
| Equal PPV | A | 100 | 100 | 75 | 25 | 45 | 55 | 0.75 | 0.45 | 0.625 |
| Equal PPV | B | 40 | 160 | 20 | 20 | 12 | 148 | 0.50 | 0.075 | 0.625 |

Equalized odds leaves a 0.321 PPV gap and 0.12 selection rate gap. Equal PPV leaves TPR and FPR gaps of 0.25 and 0.375. Base rates are 0.50 and 0.20. These illustrate arithmetic, not measured impact or causes of the rates.

## Observed PolicyOS path

`policy-engine/src/polisyos/scientist/validation/fairness_audit.py::FairnessAuditRunner.run` takes labels, predictions, scores, groups, and weights, then emits group metrics and parity tests. Authored defaults block `equalized_odds_gap` and `false_negative_rate`. PPV, FPR, TPR, and calibration error are advisory. The runner audits supplied predictions and records `decision_threshold`, but generates no alternatives.

`ir/analytics/fairness_audit_report.py::persist_fairness_audit_report` stores a typed CAS report. `scientist/validation/phase5_preflight.py::_fairness_component` reads it and blocks missing or unreconciled required intersections. `test_phase5_consumes_case_and_population_intersection_requirements` covers complete and missing scope. The report does not bind a mandate to options. Inspected dashboard paths show a readiness label and report references, not a comparison view.

## Choice and presentation

A fixed metric yields a deterministic gate with a hidden priority. A criteria view shows each option's rates and counts, without a composite score. Fairlearn v0.12 `ThresholdOptimizer` finds group specific thresholds under a chosen objective and constraint. Its equalized odds method uses ROC curves and may randomize. Sensitive features are needed at prediction. `MetricFrame` disaggregates without selecting a criterion. The credit example shows performance shifts after postprocessing. These are implementation precedents, not policy authority. [Fairlearn guide](https://fairlearn.org/v0.12/user_guide/mitigation/postprocessing.html), [versioned implementation](https://github.com/fairlearn/fairlearn/blob/v0.12.0/fairlearn/postprocessing/_threshold_optimizer.py), [MetricFrame API](https://fairlearn.org/v0.12/api_reference/generated/fairlearn.metrics.MetricFrame.html), [credit example](https://fairlearn.org/v0.12/auto_examples/plot_credit_loan_decisions.html)

Bind model, rule or threshold, cohort and group definitions, outcome horizon and maturity, criteria, and signed priority mandate in the report and Phase 5 consumer. A reviewer may accept within mandate, request evidence or another candidate, or return `blocked` or `review_required`. They cannot create the mandate. A static public table should show selected option, unmet criteria, group effects, mandate source, rule version, data cutoff, currentness, and limits. Use semantic headers, raw counts, and text labels. Do not rely on color alone. [WCAG 2.2](https://www.w3.org/TR/WCAG22/)

## Partial data and control

Suppose Group A's 12 month outcomes are complete but only 152 of 200 Group B labels have matured. Do not reuse old prevalence or treat pending labels as negative. Metrics may be unknown or bounded. Keep the earlier audit historical and mark the current choice limited or `review_required`. The report has `created_at`, model and dataset IDs, and config. Phase 5 tracks selected input currentness, but the inspected fairness reader has no label maturity cutoff or validity interval. CAS freshness alone cannot prove current outcomes.

A semantic test should carry both options through producer, CAS, and fresh Phase 5 reader. Equal base rates with identical TPR and FPR should remove the PPV gap. Permuting groups should swap rows without changing aggregate gaps. Removing one group's positive labels should make dependent metrics unresolved and block a pass. No product experiment was run.

`equity-00.md` through `equity-04.md` cover participation, rights, access, and distributional evidence. `followup.md` covers cohort and metric scope. `interactions/threshold-00.md` covers changes to recorded data. `interactions/frontiers-05.md` covers selective labels. None addresses threshold level base rate incompatibility.

## Pattern pass

P01/P02 producer and reviewer, P03 projections, P04/P09 status and warnings, P05/P20/P22/P26 authority and priority, P07/P08 rules and time, P10/P14 label validity and independence, P29/P32 reconciled content, P37/P38 gates and controls, P13 proportional scope. This proposal has `producer_missing`, `artifact_missing`, `bridge_missing`, `verification_missing`, `surface_missing`, and `semantic_test_missing`. Falsify the gap by showing a mandate bound option set with complete denominators through fresh reviewer and public consumers plus a label removal control.

Chouldechova's COMPAS analysis uses arrest based recidivism labels, an imperfect proxy for reoffending. Its algebra does not establish transport to other domains. Fairlearn's objective and randomization are implementation choices. Neither source nor these synthetic counts establish legal, causal, or policy conclusions.
