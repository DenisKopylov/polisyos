# Cue the changed action where the reader left it

## Decision

Recommend a static cue in the existing row beside status and actions. Keep row and identity stable. Name the accepted transition, such as “Pending → approved since last review.” Do not imply it withdrew an action or changed a binding. Show action loss only after current permission or lease readback. Add a border or icon beside text, without motion or color alone. Announce status politely without moving focus.

Reserve assertive speech and a focus move for a current, verified permission withdrawal while the affected action is focused or its confirmation is open. Put focus on the explanation in that same row. A revised qualification with the same action set gets only the inline cue. The interface projects status and never grants permission. Each mutation still needs server-side authorization against current state.

## Observed surface

In the inspected worktree, `DataIntelligencePanel.tsx` renders candidate identity, metric, connector, dataset, confidence, status and creation time with Approve and Reject buttons. Buttons disable for a pending mutation, missing permission or collaboration lock, not status. `requestPromotionDecision` confirms candidate identity before mutation.

`useDataPromotionCandidates.ts` sets a stale time but no polling. The app has a temporary toast and separate polite and assertive live regions. `DataIntelligencePanel.test.tsx` covers confirmation, a result fixture and a lease disabling actions at render, not an external change or permission loss during absence. `requestPromotionDecision` rechecks network after confirmation but not permission. API tests map approve and reject routes to separate permissions.

`policy-engine/src/polisyos/fabric/retrieval/service.py::RetrievalService.approve_promotion` returns true for an already-approved candidate. `reject_promotion` changes any existing candidate to rejected without undoing its binding. `policy-engine/src/polisyos/runtime/http/services/control/run_lifecycle.py::approve_promotion_candidate` maps that boolean to `binding_updated`. Thus pending → approved signals status only, not action loss or a new binding. The reader has no accepted-readback transition cue.

The proposed comparison needs the same promotion ID and queue scope across prior and current accepted reads, plus current permission and lease state. Without a comparable current read, the UI cannot claim a material transition.

## Evidence and alternatives

Becker, Pashler and Anstis found that cues to changed locations improved detection during interruption. Simons, Franconeri and Reimer found large gradual changes could go unnoticed without disruption. Stable placement may preserve orientation while leaving change unseen. These visual experiments did not test authorization review. [The Role of Iconic Memory in Change-Detection Tasks](https://doi.org/10.1068/p3035), [Change Blindness in the Absence of a Visual Disruption](https://doi.org/10.1068/p3104).

The rival is a global toast or modal on every status change. Stothart, Mitchum and Yehnert found phone notifications disrupted attention in a student lab task. Ancker et al.'s clinical observational study linked alert acceptance to work complexity and repetition, but does not establish a general alert-fatigue cause. Test interruptions conditionally. [The attentional cost of receiving a cell phone notification](https://doi.org/10.1037/xhp0000100), [Effects of workload, work complexity, and repeated alerts on alert fatigue](https://doi.org/10.1186/s12911-017-0430-8).

WCAG guidance supports status without focus change and warns frequent updates can make an app chatty. WAI-ARIA defines polite status and assertive alert, but roles do not establish actual speech. Radix Toast separates background polite from foreground assertive announcements. Its tests check accessibility-tree presence under a modal and action announcement text. This is an implementation pattern, not evidence users notice the right event. [Understanding WCAG 2.2, Status Messages](https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html), [WAI-ARIA 1.2](https://www.w3.org/TR/wai-aria-1.2/), [Radix Toast implementation](https://github.com/radix-ui/primitives/blob/1aec62ae287add1039b11585da8ee15ee8c74c0b/packages/react/toast/src/toast.tsx#L508-L523), [Radix Toast accessibility-tree test](https://github.com/radix-ui/primitives/blob/main/packages/react/toast/src/toast.test.tsx#L566), [Radix Toast action-announcement test](https://github.com/radix-ui/primitives/blob/main/packages/react/toast/src/toast.test.tsx#L918-L919).

## Distinguishing replay

Use two rows. P-17 was pending when the reviewer left, then another authorized reviewer approved it. On return, accepted readback says approved. Keep P-17 in place and cue the status transition, without withdrawing actions or claiming a binding update. P-18 stays pending. An identical P-18 read and a qualification detail change with the same actions are unchanged controls. They must not cause repeat alerts, focus movement or an action-loss cue. A failed refresh says status is being checked, not approved or rejected.

Separately, the reviewer opens Reject confirmation for P-18, then current permission readback withdraws `evidence.promotions.reject`. Cancel the stale confirmation, explain the removed action at P-18 and move focus there. Attempt a stale submit and record API authorization. The existing lease test checks a lock at mount, not withdrawal during confirmation.

Compare inline treatment with foreground interruption only for the permission-withdrawal branch. Record status and action recall separately, stale attempts and server refusals, missed eligible work, resumption time, focus destination, accessibility-tree events and supported screen-reader output. Check high-zoom reflow. The proposed replay and human study were not run.

**Pattern pass.** P04 requires mixed status and eligibility composition. P05 keeps the cue a projection rather than authority. P09 needs a defined lifetime for the changed-state cue. P10 calls for a semantic replay beyond DOM presence. P13 limits interruption to a decision-relevant event. P27 points to the existing promotion-review owner. For this cue, the old/current accepted-readback binding is `bridge_missing` and the behavior check is `semantic_test_missing`. Accept only if a changed current authorization is visible at its stable row and stale requests are refused, while repeated or unchanged reads produce no extra interruption. Falsify the recommendation if the inline cue causes more missed material changes or stale action attempts than a conditional interruption, or if the interruption imposes meaningful resumption cost without improving correct action selection.
