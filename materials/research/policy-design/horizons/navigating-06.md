# Same Point, Changed Boundary: Resuming an Interval-Based Decision

**Decision.** When a reviewer returns after interruption and the point estimate is unchanged but its interval crosses an owner-set reference, should the card show a typed “since you saw this” qualification, or a current reading with an explicit comparison of two exact editions? Keep the current packet readable and offer the direct comparison. A short resumption line may summarize a verified comparison, but it must link to both bases and never stand alone as a status judgment.

## Confirmed path

**Confirmed.** `policy-engine/src/polisyos/scientist/nodes/builtins/decide/decision_packet/uncertainty_sections.py::_load_selected_interval` resolves a selected `UncertaintyEnvelopeRef`; `_project_interval` carries bounds, point, confidence level, interval semantics, propagation method, source, gate eligibility, and exact envelope reference. `DecisionCardView` renders those fields through `ReportedIntervalSummary` and links using the artifact ID and manifest-profile digest. Its tests distinguish an 80% interval from unknown level and verify the exact link. `ArtifactInspectorEditionRead.integration.test.tsx` verifies exact historical-edition reads and an unavailable state when that edition cannot be resolved.

**Inference.** That is a single-edition path. In the inspected code I found no pairwise packet comparison and no typed last-seen baseline. `DecisionCardView.tsx` says its `generatedAt` is not an admitted epoch. The adjacent `publicationPacket.ts::buildThresholdMicrocontract` emits `threshold: null`, so the threshold stays an explicit institution-supplied input here. The missing links are `bridge_missing` from interval editions to the owner’s rule, `surface_missing` for a comparison view, and `semantic_test_missing` for the resulting action relation. No tests were run.

## Evidence and alternatives

ICH E9(R1) distinguishes estimand, estimator, and estimate, and says sensitivity analyses target the same estimand. A changed target can change the meaning of the number. This is clinical-trial guidance, useful as a discipline rather than a universal policy rule. [ICH E9(R1)](https://www.pmda.go.jp/files/000269157.pdf#page=7)

Pinned `statsmodels` v0.14.5 `CompareMeans.summary` selects t or normal and pooled or unequal-variance intervals. Its matching two-sample test confirms `tconfint_diff` is unchanged when only `ddof` changes, a no-effect parameter control. This is implementation evidence, not policy authority. [Source](https://github.com/statsmodels/statsmodels/blob/v0.14.5/statsmodels/stats/weightstats.py#L837-L874) · [matching test](https://github.com/statsmodels/statsmodels/blob/v0.14.5/statsmodels/stats/tests/test_weightstats.py#L332-L370)

ONS distinguishes data or method revisions from error corrections. The Green Book defines a switching value by when an option changes against a decision criterion. Both support naming update cause and rule relation, not supplying PolicyOS’s rule. [ONS revisions policy](https://www.ons.gov.uk/methodology/methodologytopicsandstatisticalconcepts/revisions/guidetostatisticalrevisions) · [Green Book 2026, §6.101–6.104](https://assets.publishing.service.gov.uk/media/6ae0ba897b7111c482d80a3b/The_Green_Book_2026.pdf)

Kale et al. found mean markers can bias effect and decision judgments. Trafton et al.’s 17-worker, 8-second-warning study supports resumption cues, not this badge. W3C’s `status` role can announce a real update without moving focus. [Kale et al.](https://doi.org/10.1109/TVCG.2020.3030335) · [Trafton et al.](https://doi.org/10.1016/S1071-5819(03)00023-5) · [WAI-ARIA ARIA22](https://www.w3.org/WAI/WCAG22/Techniques/aria/ARIA22)

A typed “since seen” line is quick but can misstate a change when baseline, estimand, applicability, or interval meaning differs. Explicit comparison costs one more action and exposes comparability. Keep it as the primary view, with a summary only when exact references and basis resolve.

## Probe and interaction

**Proposal.** Supply one versioned owner rule stating that the lower bound of an eligible 95% interval for avoided missed evening visits must be at least `+5 pp` in every district before expansion is eligible for review. Its fallback says keep the existing pilot and request missing evidence by 30 June. Values below are synthetic.

| Exact reading | Evidence | Expected available action under the supplied rule |
| --- | --- | --- |
| Baseline E1 | Both districts, estimate `+7 pp`, 95% confidence interval `[+6, +8] pp` | Both lower bounds clear `+5 pp`; eligible for the owner’s expansion review |
| Current E2 | North remains `+7 pp` with interval `[+4, +10] pp`; South applicability is `not_established` | Partial result; hold expansion, keep the pilot, request South evidence by 30 June |
| Reformat control | Same exact source values and rule as E1, with only locale or decimal precision changed | No evidence change; preserve E1’s available action |

For a fully comparable North E2, the changed lower bound crosses the owner threshold while the point remains `+7 pp`. Say that this edition no longer clears that rule. Do not generalize North to South or call it a global loss of evidence quality. If E2 changes the estimand or substitutes a heuristic range for the 95% interval, mark it incommensurable. If required method, level, applicability, or interval semantics are absent, mark comparison unspecified.

Show the current reading first, then a keyboard-operable “Compare with E1” action. Align both exact artifact and profile refs, point, bounds, meaning, method, scope, threshold, and consequence. Keep the prior edition openable. Use text as well as color, avoid motion-dependent transitions, and announce a real refresh with contextual status without taking focus. The view reports a candidate relation under the institution’s rule. It cannot authorize expansion or publish for the institution.

Compare the two layouts after an interruption. Measure correct action and reason, false “worse support” classifications, recognition of an incomparable or missing basis, and time to resume. Include keyboard-only and screen-reader passes. Hold source values and rule fixed for the format-only control. Falsify this recommendation if a typed qualification yields equal action and classification accuracy at lower cost, or if the current route already compares exact editions and preserves the mixed-scope hold. No experiment was run.

**Pattern pass.** P03 covers the visible comparison, P04 mixed states, P05 authority, P07/P08 rule and time roles, P10 semantic adequacy, P13 proportional reuse, P32/P37 resolved evidence and predicate provenance, and P38 the distinction between change in bytes and change in the property. The reference-threshold producer remains `producer_missing`; the cross-edition relation is `bridge_missing` until recomputed from both resolved envelopes and the owner’s rule.
