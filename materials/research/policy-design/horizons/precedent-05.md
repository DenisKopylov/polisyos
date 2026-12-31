# Price a warm hint before selecting a method

## Decision

Retain the guarded warm-start owner for optimizer parameter search. Test transfer into method selection only as candidate input among registered methods: compare cold selection, reuse of at most two target-bound warm evaluations with fresh verification and cold fallback, and unconditional reuse. Stop if verified downstream savings do not cover admission, verification, readback, retry, and rollback costs. The arithmetic below is synthetic, not a local measurement.

## Confirmed local route

`foundry/methods/selection/advisor.py::select_value_method_for_problem` snapshots the catalogue, enforces route constraints, calls the advisor, and returns a selection receipt with dispositions and alternatives. Its query supports cost and runtime budgets. The inspected call passes no warm-start object. The advisor predictor accepts positive observation counts with positive latency without requiring observed success or target-fingerprint match; quality quantiles use all rows. The global history getter does not import persisted JSONL on startup. These boundaries show risk, not an observed bad selection.

A separate route in `scientist/methods/search/strategies/transfer.py` and `scientist/methods/autotune/warm_start.py` binds runs to space, objective, bounds, split, units, origin, tenant, directions, and objective rules. Its bridge caps returned evaluations, and Bayesian optimization checks provenance and compatibility again. Runtime search persists and cold-reads its ledger. Existing tests cover same-history reuse, binding/rule mismatch, quotas, diagnostics, and readback. This is optimizer search, not method selection; the ledger does not show that transfer improves method choice after full costs.

## Evidence and inference

Poloczek, Wang, and Frazier report benchmark gains when related source runs inform Bayesian optimization. Perrone et al. also test transfer across related tasks. Both motivate an experiment, not universal transfer. Eaton and desJardins treat irrelevant sources as negative transfer and compare target error with and without transfer. Scikit-learn 1.7.2 provides a useful narrower test pattern: gradient boosting warm-start appends stages on the same data; its tests compare warm and cold fits and show that changed `max_depth` affects new trees, not old ones. That example does not establish cross-policy transfer.

Inference: a historical winner may save search work yet mis-rank a method after a target objective or constraint changes. Existing optimizer fingerprints can reject a changed rule when the rule is represented. No local loss from transfer has been demonstrated.

## Proposed comparison and economics

Hold the current catalogue, evaluator, budget, and sealed target cases constant. Cold selection uses current evidence. Guarded reuse admits at most two rows after exact target/rule binding; missing, stale, censored, mixed, or verifier-disagreeing rows trigger cold fallback. Unconditional reuse uses history or the previous winner without per-case checking. Record choice, current-target outcome, source refs, candidate status, retries, readback, fallback, and total work. A warm hint stays `candidate_unverified`; current-target evidence must support any recommendation.

Synthetic units: cold execution plus final readback costs 12 per target. Guarded reuse costs 5 for the warm attempt, 2 for independent verification, and 0.5 for reconciliation/rollback. Assume 20% of targets are censored or mismatched after the attempt and pay a full 12-unit cold fallback. History extraction, qualification, and readback cost 74 fixed units. Guarded per-target cost is `5 + 2 + 0.5 + 0.2×12 = 9.9`, saving 2.1; break-even is `74 / 2.1`, or 36 targets. At 50 targets, total guarded cost is `74 + 50×7.5 + 10×12 = 569`, versus 600 cold, saving 31. Leaving out verification or fallback makes the comparison invalid.

Negative control: an old objective maximizes total service coverage in two districts of 50. Its warm incumbent covers 50 North and 40 South. The new target adds an 85% floor in each district; another known method covers 43 in each and passes. The warm incumbent can save one unit while missing the new floor. If the floor is represented in the objective-rule fingerprint, admission should reject the old run; if absent, the test exposes that gap.

## Closure signal

Relevant register patterns: P02/P25 (bridge and incomplete frontier), P04/P05 (status and authority), P07/P08 (rule and time replay), P10/P14 (semantic adequacy and source dependence), and P13 (marginal cost). For the proposed Foundry advisor transfer, missing labels are `bridge_missing` and `semantic_test_missing`. Acceptance needs a same-target positive control, the changed-floor negative control, no increased target misses, and net savings after charged work. Stop if the signal fails or the method consumer already binds and accounts for the complete route. Tests and benchmark were not run for this note.

## Examined sources

- Poloczek, Wang, and Frazier, [Warm Starting Bayesian Optimization](https://arxiv.org/abs/1608.03585), related-run benchmarks.
- Perrone et al., [Scalable Hyperparameter Transfer Learning](https://proceedings.neurips.cc/paper_files/paper/2018/file/14c879f3f5d8ed93a09f6090d77c2cc3-Paper.pdf), related-task experiments.
- Eaton and desJardins, [Selective Transfer Between Learning Tasks Using Task-Based Boosting](https://doi.org/10.1609/aaai.v25i1.7932), negative transfer and source selection.
- scikit-learn 1.7.2 [implementation](https://github.com/scikit-learn/scikit-learn/blob/1.7.2/sklearn/ensemble/_gb.py#L3431-L3507) and [matching tests](https://github.com/scikit-learn/scikit-learn/blob/1.7.2/sklearn/ensemble/tests/test_gradient_boosting.py#L3326-L3407), same-data incremental behavior only.
