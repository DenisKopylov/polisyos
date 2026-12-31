# Motion 01 — Microfeedback for protected evidence disposition

**Decision.** Decide whether approve and reject need distinct states for reviewer intent, request delivery, and current binding result. Recommend per-candidate feedback that reports each transition. A local confirmation records intent, a parsed HTTP reply reports the route response, and a current readback supports a claim that the binding is available.

## Confirmed path

`policy-engine/apps/runtime-dashboard/src/features/evidence/components/DataIntelligencePanel.tsx` owns `requestPromotionDecision` and the candidate buttons. A click opens `useAlertDialog().confirm` with metric, connector, dataset, and action. The adjacent reason input is read on confirmation. Offline checks run before and after the dialog. The native buttons also check permission, collaboration lock, and `isDecisionPending(candidate.promotionId)`.

`policy-engine/apps/runtime-dashboard/src/features/evidence/hooks/useLivePromotionDecision.ts` wraps separate TanStack mutations. Pending covers the POST and errors are exposed. Success discards the response and starts candidate and evidence-context invalidation without awaiting the read. The panel shows `ApiErrorAlert` and no per-candidate success outcome. TanStack documents mutation pending, error, and success states, and that awaited invalidation keeps pending active through refetch ([mutation lifecycle](https://tanstack.com/query/latest/docs/framework/react/guides/mutations), [invalidation lifecycle](https://tanstack.com/query/latest/docs/framework/react/guides/invalidations-from-mutations)).

The client posts to `approve_data_promotion` or `reject_data_promotion` in `policy-engine/src/polisyos/runtime/http/routes/control.py`. Both routes require authorization and step-up. `run_lifecycle.py` maps the service result to `PromotionDecisionResponse`. In `fabric/retrieval/service.py`, the candidate queue is an in-process ordered map. A newly approved candidate updates the Fastlane binding registry and refreshes its search index. An already-approved candidate returns true before `_promote_binding` runs. Registry persistence is conditional on `POLISYOS_RETRIEVAL_PROMOTION_PERSIST`, whose default is false. The response has `status`, `message`, and `binding_updated`, without a binding revision or currentness readback. Missing approval returns status `rejected`. Reject uses that status whether the candidate existed or was missing. The live hook drops the message and flag. The candidate list can report runtime candidate status. This path gives no version-bound binding readback.

## Inference and pattern pass

The dialog records deliberate intent. A successful POST parse is a route response. Candidate status and current binding usability are separate facts. The response cannot distinguish all outcomes in a typed way. Closest local work, `science-05.md`, treats confirmation as a trace obligation. This note narrows that concern to reviewer feedback between confirmation, response, and readback.

Relevant patterns are P04, P05, P09, P10, P12, and P32. The visible result and uncertain-ack paths are `surface_missing`. The applied-versus-lost-ack semantic case is `semantic_test_missing`. The gap sits in the consumer surface and handshake. The approve action governs a retrieval source binding. Its UI carries no policy publication authority.

## Competing approaches

A short debounce and generic toast can suppress a rapid double click. GOV.UK Frontend v6.6.0’s [`Button` implementation](https://github.com/alphagov/govuk-frontend/blob/v6.6.0/packages/govuk-frontend/src/govuk/components/button/button.mjs#L70) uses a one-second debounce. Maintainers’ [issue #2498](https://github.com/alphagov/govuk-frontend/issues/2498) explains why a timer cannot cover slow or later resubmission. GOV.UK guidance recommends visible waiting feedback and server-side duplicate protection ([button guidance](https://design-system.service.gov.uk/components/button/)). This option leaves a lost response and a changed candidate unresolved.

A per-candidate model reuses confirmation, permission checks, pending state, and the error component. Extend response and readback only enough to name applied, already current, missing or stale, and unresolved outcomes. Keep automatic retries and polling out. Miller separates control acknowledgement, system response, and task-result feedback, while calling timing estimates indicative ([1968 paper](https://doi.org/10.1145/1476589.1476628)).

## Proposed interaction

- **Intent:** click, Enter, or Space opens confirmation naming the action and candidate. Cancel or Escape sends nothing and restores focus. Keep the reason with this submission.
- **Pending:** after confirmation, disable both actions for that candidate and show “Submitting approval/rejection for …” in the row. Announce the status without moving focus. Use text feedback. If a spinner is added, suppress motion under reduced-motion preferences.
- **Applied:** show “Recorded” only when the response and fresh readback match the requested action and binding state. Include a revision or timestamp if available. Keep this distinct from policy admissibility.
- **Stale or unavailable:** explain that the candidate changed or disappeared, preserve its identity and action in the message, refresh the row, and require a new review. Offline preflight means no request was sent. A timeout, disconnect, or server failure after submit is “Outcome unconfirmed.” Offer a user-triggered status check and no blind POST retry.

A concrete mixed case is a reviewer confirming an old dialog after another actor removed the candidate. The service returns HTTP success with a missing-candidate message. The mutation then appears successful and the response is discarded. After reading the outcome, report that no action applied and the candidate is unavailable.

## Distinguishing check and boundary

Exercise keyboard confirm and cancel, an applied approval, a stale candidate, and a commit with a dropped response. Count POSTs and readbacks. Cancel must send zero POSTs. A dropped response must show uncertainty, avoid a second POST, and reconcile on explicit read. Check screen-reader announcement, focus, and reduced motion. `useLivePromotionDecision.test.tsx` already protects the sibling control that offline, timeout, 408, 429, and 5xx failures leave queue and replay disabled. `ApiErrorAlert` has an `unconfirmed` mode used by `OverviewTab.tsx`. Reuse it here.

Falsifier: if a current promotion API supplies version-bound binding readback and the panel distinguishes applied, stale, missing, and transport-uncertain outcomes through keyboard and assistive-technology checks, keep the existing interaction and retain these semantic cases as regression coverage. WCAG 2.2 requires status messages to be programmatically determinable and available without taking focus. The WAI-ARIA button pattern specifies Enter and Space activation ([WCAG 4.1.3](https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html), [button pattern](https://www.w3.org/WAI/ARIA/apg/patterns/button/)).
