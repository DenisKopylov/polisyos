# Show why profile recommendations are contested

## Decision

Extend ProfileComparisonView to show the reason and bound recommendation records at first read. Keep it candidate-only. Offer read-only links to exact profile evidence when refs reconcile. Add no resolve, accept, or publish action.

## Observed path and state set

ArtifactInspectorPage.tsx renders the comparison only for JSON bound to the selected manifest profile, after its read completes and when the preview is not truncated. ProfileComparisonView.tsx checks roster and selection bindings, bundle readback, and recomputes disagreement from evaluator outcomes or major-recommendation signatures. The contested view says “Models disagree” and “Comparison only. Each answer remains a candidate.” It shows IDs and outcomes, but not the differing recommendation or typed reason.

The producer fixture test_complete_disagreement_is_contested_and_keeps_both_variant_refs in test_model_variant_adjudication.py has two complete variants returning APPROVE, with explicit policy_action values targeted_credit and universal_grant. The report is contested with reason multi_model_policy_disagreement and both refs. This is a fixture, not a live deployed record. The dashboard different-actions fixture has maintain and withdraw signatures but no policy_action. A signature can fall back to claim text, so label it a comparison key unless a reconciled row carries the optional typed action.

| Before | Proposed view | Recovery or control |
| --- | --- | --- |
| Contested: heading and outcomes only | Keep “Models disagree”; add “Both complete profiles returned APPROVE. Their major recommendations differ.” Show both records and “Reason: multi_model_policy_disagreement.” | Open each exact reconciled profile evidence ref. |
| Successful schema response with no keys | Existing “No schema keys” and “Schema endpoint returned no top-level keys for this artifact.” | No recovery action is needed. |
| Parsed but unverifiable comparison | Existing “A complete comparison could not be verified from this view.” | Use the existing route error or profile-mismatch message when known. |
| Mismatched, truncated, or unverified comparison | Keep values hidden and show the existing failure where available. “Withheld” is not a separate status here. | Reopen only a profile with a valid ref. |
| Filtered results | No filter control or filtered state exists on this route. | Do not describe absence as no results. |

## Composition

Put the contested heading, summary, candidate-only sentence, and authority_effect: none before two labeled records. Each shows model/profile IDs, evaluator outcome, optional policy_action, claim ID, and evidence refs. Show targeted_credit and universal_grant only as candidate actions when those typed fields are present. Put the reason immediately below the pair. Arrange records side by side on wide screens and stack on narrow screens.

Atlas EmptyState accepts title, body, and optional actions: ReactNode, with no status or reason prop. It renders .atlas-empty, an h3 using text-lg font-semibold, muted text-sm body, and actions after mt-4. The story pairs “No promotion candidates” with “Open evidence fabric”. CSS uses a 1px var(--panel-border-color) border, 22px radius, var(--panel) background, var(--rim-light) shadow, 30px block and 24px inline padding, and centered text. Light tokens resolve to rgba(23, 25, 29, 0.08), rgba(255, 255, 255, 0.85), and an inset white rim. Dark tokens resolve to rgba(245, 239, 226, 0.08), rgba(41, 33, 29, 0.92), and the existing two-inset rim. Keep the comparison’s neutral border-line rounded-xl p-4 frame and explain conflict in text labels.

## Evidence and discriminator

Carbon’s EmptyState.svelte sets retry only for kind="error" and dispatches retry from that action. Its no-results example ties copy to the query and offers Clear search. These distinguish empty results from error recovery. Polaris also keeps empty, populated, and error states distinct, and its migration guide asks teams to test transitions and actions. [Carbon component](https://github.com/carbon-design-system/carbon-components-svelte/blob/master/src/EmptyState/EmptyState.svelte) · [Carbon example](https://svelte.carbondesignsystem.com/components/EmptyState) · [Polaris Empty state](https://shopify.dev/docs/api/app-home/latest/web-components/feedback-and-status-indicators/empty-state) · [Polaris migration guide](https://shopify.dev/docs/apps/build/app-home/migrate-from-polaris-react/empty-state)

Gentile, Donmez, and Jamieson found normative-plus-contrastive examples improved hit rate and discrimination of correct versus incorrect model advice in a hydraulic maintenance task. That task does not establish a PolicyOS effect, but supports placing the concrete difference beside its reason. Young and Wogalter found improved warning comprehension and recall with conspicuous text plus compatible pictorials in two instruction-manual experiments. Their bundled salience manipulation does not license icon-only status. [Gentile et al.](https://doi.org/10.1016/j.artint.2023.103945) · [Young and Wogalter](https://www.safetyhumanfactors.org/wp-content/uploads/2020/07/28%29Young%2CWogalter%281990%29.PDF)

Keep keyboard order in source order, show focus on each evidence link, and do not move focus when comparison updates. Put a valid empty heading in normal reading order. If a filter is added later, keep focus on its control and announce no results through a persistent status region; WCAG treats a message as a status when it does not take focus. The current EmptyState accessibility test checks axe only, so keyboard and assistive-technology behavior remain unmeasured. [W3C status messages](https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html)

The distinguishing review is unrun. Compare the APPROVE pair with a same-action negative control. Ask reviewers to state each candidate action and reason, then select its evidence link. Also compare successful empty schema with failed or mismatched schema while prior keys stay fixed. Empty must say no keys; failure must say unavailable and expose no stale keys. Include keyboard-only traversal and an assistive-technology read-through. Falsify the design if reviewers mistake APPROVE for agreement, mistake a signature for a typed action, or cannot reach exact evidence.

## Pattern pass

P03 marks the gap between typed disagreement data and the report. P04 keeps disagreement separate from outcome status. P05 and P15 preserve candidate status and authority_effect: none. P10 motivates the distinguishing review. Missing labels are surface_missing for reason and evidence links, and semantic_test_missing for reading the mixed case. No tests, builds, browser session, live service, or user experiment were run.
