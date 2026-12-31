# Multinomial choice labels and numerical references

Candidate research from a bounded source audit. No tests, numerical experiments, package installs, or downstream product runs were performed.

## Observed method and path

In `policy-engine/src/polisyos/foundry/methods/catalog/econometrics/discrete_choice.py:210-252`, `MultinomialLogitEstimator` marks the outcome as categorical, then `pure_step` casts it to integers. At lines 255-301, `np.unique` sorts observed codes, the method indexes them in that order, and it allocates `J-1` coefficient rows. The last sorted class is the zero-logit reference. Row *i* represents `classes[i]` against `classes[-1]`. The returned coefficient matrix and ordered `classes` let a careful reader reconstruct this convention, but the result has no explicit reference field or per-row class binding. It also discards the internally calculated probability matrix and returns accuracy, coefficients, classes, and counts. The established risk is coefficient interpretation; no mislabeled probability output was found.

Changing the reference in a fully converged softmax model changes each coefficient by subtracting the new reference's vector, while probabilities remain equal after decoding class identities. This implementation runs a fixed number of updates, defaults to 100, and reports no convergence status. Invariance across finite refits is therefore unestablished. A single-class input implies zero coefficient rows, one internal probability column of ones, and accuracy 1.0. This follows from lines 259-300 and was not executed.

The estimator is registered at `_registry_boot.py:95-99` and exported by the econometrics facade. The only model-specific test reference found is `tests/unit/foundry/methods/catalog/econometrics/test_registration.py:7-15,39-43`, which checks name availability. A bounded search of `policy-engine/src` found no model-specific production caller or reader by this method name. For a user-facing probability capability, this audit establishes the producer and registration only. `artifact_missing`, `verification_missing`, `bridge_missing`, `consumer_missing`, `surface_missing`, and `semantic_test_missing` remain for that claim. The generic Foundry runtime may have other callers.

## Primary implementation comparisons

Statsmodels 0.15 `MNLogit` accepts string, integer, and float outcomes, and documents a `names` mapping from dummy columns to original categories. Its source stores the mapping and describes column 0 as the base case, with parameter rows aligned to other categories. That differs from PolicyOS's last-sorted-class reference while preserving category identity for interpretation. [statsmodels MNLogit API](https://www.statsmodels.org/stable/generated/statsmodels.discrete.discrete_model.MNLogit.html) and [statsmodels discrete-model source](https://www.statsmodels.org/stable/_modules/statsmodels/discrete/discrete_model.html) show these details.

Scikit-learn 1.6.1's `LogisticRegression.predict_proba` returns one column per class in `classes_` order. Its official tests check that `classes_` equals observed unique labels, probability shape matches class count, rows sum to one, and argmax agrees with labels in a three-class case. [LogisticRegression API](https://scikit-learn.org/1.6/modules/generated/sklearn.linear_model.LogisticRegression.html) and [the pinned 1.6.1 test helper](https://github.com/scikit-learn/scikit-learn/blob/1.6.1/sklearn/linear_model/tests/test_logistic.py#L59-L73) and [three-class test](https://github.com/scikit-learn/scikit-learn/blob/1.6.1/sklearn/linear_model/tests/test_logistic.py#L134-L137) are useful alignment references. Their differing objectives and solvers make these interface comparisons unsuitable as numerical benchmarks. Neither implementation verifies that the chosen category set or label-to-law mapping has institutional authority.

## Acceptance controls

Use fixed observations with semantic choices A, B, C and counts 3, 2, 1. For an intercept-only model, one update at learning rate 1 with C as the reference starts from uniform probabilities and gives logits `(1/6, 0, 0)` in A/B/C order. Re-express that same logit vector under reference A by subtracting A's coordinate. The result is `(0, -1/6, -1/6)`, with exactly equal softmax probabilities. This is a coordinate change of one fitted vector.

Now relabel A/B/C as 2/1/0 and refit from zero for one update. The current code sorts the codes and uses A as the reference, producing logits `(0, 0, -1/6)` in semantic A/B/C order. Those probabilities differ from the first fit. This analytic calculation follows the update at lines 272-284; no product test was run. Acceptance must keep two checks separate. Exact re-expression of one logit vector must preserve decoded probabilities. Two finite refits may differ, so compare them only after convergence is established. An order-preserving recode to 10/20/30 is a control for label renaming without changing reference order.

For the disappearance control, retain the expected universe A/B/C but remove every C observation. The current method sees only two classes, selects the largest observed code as reference, and emits a two-class result without checking an expected universe. One-class input additionally yields the degenerate accuracy above. The contract should carry expected classes separately from observed support and return a typed limitation or refusal when a required class is absent; it should not invent probability for an unobserved class.

## Minimal reuse and authority

Extend this estimator boundary only for an actual consumer. Bind each coefficient row to its class and reference, carry expected classes and observed support, and report convergence. If probabilities are needed, emit a class-aligned vector using the same binding. A reference can be explicit or use a recorded numerical default. Any legal or policy baseline needs separate institutional evidence; numeric ordering cannot establish the status quo, lawful default, or admissible action. The fit remains a candidate calculation until its inputs and interpretation are grounded.

The register pass covers P01/P02 for a real bridge and consumer, P04/P05 for status composition and purpose-limited authority, P07 for replaying the class mapping/reference, and P10 for the semantic controls. P15 applies if generated label mappings or method choices are promoted without producer evidence. The target pattern is an identity-bound output consumed on a real path and refused or limited when labels permute incorrectly or expected class support disappears.

## Practical consequence

Do not read a coefficient row as a legal baseline or policy preference from array position alone. This finding would be disconfirmed by an existing production reader that consumes a typed, versioned class-to-row mapping, validates the expected class set, and passes both analytic re-expression and disappearance controls; that path was not established here.
