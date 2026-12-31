# Keep model-copy votes out of candidate ordering

## Decision

When profile payoffs conflict and model weights are unknown or linked, show the admissible comparison range and its break-even weight. Keep a shortlist when the range crosses that threshold. Copied model or option rows add no support. A distinct, source-supported intervention can change the candidate frontier after its payoff basis is verified.

## Confirmed PolicyOS path

`_profile_comparison_payload()` in `policy-engine/src/polisyos/runtime/http/services/control/nl_pipeline.py` admits two or three selected profiles, binds each to a model and selected variant, and reopens its persisted Trinity bundle. `build_model_variant_adjudication()` records explicit workflow selection and marks repeated variant IDs unestablished. `test_profile_comparison_requires_one_completed_variant_per_selected_profile` covers reordering, missing readback, swapped bundles, and an unrequested row.

In the current working tree, `ProfileComparisonView.comparisonFrom()` rejects repeated profile/model IDs and validates bindings. The view renders candidate actions from producer records carrying `authority_effect: none`, and its `different-actions` test checks profile/action association. The committed `HEAD` view, inspected with `git show HEAD:policy-engine/apps/runtime-dashboard/src/features/artifacts/components/ProfileComparisonView.tsx`, shows IDs, outcomes, and verdicts only. Candidate-action rendering is an uncommitted change. The clone calculation stresses a naive equal-vote rule. The current runtime has no weighted ranker.

Distinct model IDs can still share code, data, or training lineage. Matching payoff rows can prompt identity review. Check model and intervention provenance before resolving identity. No common payoff table, model-family lineage, joint weight set, or weight-aware consumer exists here. This capability is `absent/unallocated`.

## Exact identity counterexample

Use a synthetic fixed outcome basis with higher scores preferred. M1 gives candidates A and B scores `(8, 4)`. M2 gives `(2, 7)`. Let `p` be M1's share and `1-p` M2's share. Then `U(A)-U(B) = 9p-5`, so the tie is exactly at `p=5/9`. Under a declared synthetic range `p ∈ [1/3, 2/3]`, the difference spans `[-2,+1]`, leaving the pair contested. Equal votes select B by `0.5` points at `p=1/2`.

Add a distinct-ID clone with verified M1 lineage. Equal votes across three rows give its family `2/3` of the weight, and A wins by `1`. The payoff evidence stays fixed. If the family total stays `q=w(M1)+w(clone)`, the difference remains `9q-5` and the bound stays `[-2,+1]`. Model-error dependence and weight uncertainty are separate inputs. An unverified correlation supplies no weight discount.

A duplicate option row is a different operation. Repeating B under another label leaves the A/B difference and `5/9` threshold unchanged when the action identity and basis reconcile. A row-count win rate can split a tied candidate’s tally, so show the tie against one reconciled action key. Ground that key in option provenance. As a positive control, let C be a distinct, independently supported mechanism with scores `(5, 8)`. C exceeds B by `1` under every nonnegative normalized weight and ties A at `p=2/3`. Across the stated range C weakly dominates both. The frontier changes after C’s mechanism and evidence are admitted.

## Recommendation and next action

Keep the current inspector and explicit selection branch. Extend the read-only comparison only when each candidate payoff is bound to the same outcome, population, period, baseline, rule version, and profile evidence. Represent admissible model weights as a declared joint set `W`. For each pair show `min(w·Δ)`, `max(w·Δ)`, and the exact break-even boundary. A unanimous direction across a reconciled finite roster can be shown conditionally under nonnegative normalized weights. When the interval crosses zero, show `contested`. With no supported `W`, this crossing example remains unresolved and broader model-universe claims stay unestablished. Keep stale or missing profiles `partial`. Reopen or acquire their evidence before recomputing.

SMAA explores preference-weight space and shows which valuations produce each rank. The original SMAA and SMAA-2 papers support this sensitivity framing. Their acceptability shares describe results under an assumed weight distribution. The shares carry no model-trust interpretation in PolicyOS. [SMAA](https://doi.org/10.1016/S0377-2217(97)00163-X) · [SMAA-2](https://doi.org/10.1287/opre.49.3.444.11220). PySensMCDA 2.0.0 `simulate()` samples a uniform simplex when weights are omitted and accepts caller-provided samples. `exact_acceptability()` supports linear constraints for deterministic additive models. These functions are sensitivity references without model identity or authority semantics. [simulation source and example](https://pysensmcda.readthedocs.io/en/latest/_modules/pysensmcda/smaa/simulate.html) · [exact constrained route](https://pysensmcda.readthedocs.io/en/latest/_modules/pysensmcda/smaa/exact_acceptability.html).

RDM uses models to stress-test strategies across plausible futures and expose vulnerabilities. [Lempert, RDM chapter](https://link.springer.com/chapter/10.1007/978-3-030-05252-2_2). Pennell and Reichler found shared model-error structure and an effective ensemble smaller than the nominal 24 climate models. This supports checking dependence, with no transferable discount formula for PolicyOS variants. [Pennell and Reichler, *On the Effective Number of Climate Models*](https://doi.org/10.1175/2010JCLI3814.1).

A static alternative needs no chart or interaction. Use a semantic table with a caption, scoped action and model-family headers, exact payoffs, `W` bounds, and text for pairwise ranges and thresholds. State `contested` and `partial` in text. The next consequential action is to reconcile lineage and evidence, then ask the authorized weight owner whether the threshold lies inside the accepted range. The readout stays candidate-only with `authority_effect: none`.

## Pattern pass and falsifier

P03 exposes basis and uncertainty. P04 distinguishes `partial` from `contested`. P05 preserves `authority_effect: none`. P10 requires the clone control. P14 requires effective-independence evidence before counting support. P20 keeps value weights separate from model-combination weights. P13 favors this projection over a new ranking engine. The decisive test is unrun: add an identity-verified M1 clone and require `[-2,+1]` to remain while naive equal votes change. Add a duplicate option and require the threshold to stay `5/9`. Then add supported C and require the frontier to change. Falsify this proposal if the reader already resolves identities and weight constraints and preserves the same pair bounds. No tests, builds, or runtime experiments were run.
