# Return from evidence to the obligation it can change

## Decision

Test a persistent obligation summary with accessible source return before a fragmented-reading metric. Measure whether, after opening a source, a reviewer identifies the same obligation and exact contrary artifact/version/date. Record action separately. Dwell, open attestations, revisit counts and log volume are not substitutes.

## Confirmed local path

`HumanDecisionGate.tsx::HumanDecisionGate` shows gate status, request and mandate terms, required evidence digests and action fields. Each evidence row shows an `Open evidence` button or an `opened` badge derived from `completed_artifact_digests`. The full packet is under a collapsed verified-facts disclosure. `humanDecisionFormScopeKey` binds drafts to the request, basis, mandate, role and deadline identity.

In `CaseWorkspacePage.tsx`, the open callback fetches bytes bound to the exposure session, exports them with `exportCapturedResponseBytes` as a browser download, then revalidates the exact continuation. The route test checks `evidence → download → revalidate` and the returned bytes. These controls establish delivery and gate binding. They do not expose an in-page reading position, an obligation anchor, a source-to-obligation backlink or an application focus destination. Native download and assistive-technology behavior were not observed. The `opened` badge is exposure bookkeeping, not a claim that a person read or understood the item.

This differs from `horizons/reviewui-02.md` on rule cues/stale drafts, `reread-07.md` on source/version correctness, `burdenqueue-01.md` on alert timing, and `interactions/transfer-02.md` on case selection. `interactions/interruption-00.md` concerns route recovery; `interruption-05.md` concerns status announcements. This case measures return from a source to its governing obligation.

## Evidence and limits

I read the full experiment text for Trafton et al. and Chandler and Sweller, plus the EyeBookmark paper. Trafton et al. randomized 17 Naval Research Laboratory employees between an eight-second warning and immediate interruption during a simulated resource-allocation task. The warning group prepared more and resumed faster. This was not policy reading ([Trafton et al., 2003](https://doi.org/10.1016/S1071-5819(03)00023-5)). Cane et al.’s accessible abstract describes two paragraph-reading experiments with spoken interruptions. An interruption-location cue aided resumption in one experiment, while extra consolidation time did not. The publisher text was not accessible. This does not establish semantic source recovery in a policy packet ([Cane et al., 2012](https://doi.org/10.1080/17470218.2012.656666)).

Jo et al. found that block and sentence marks reduced resumption lag in a controlled Korean-paragraph prototype, while comprehension accuracy did not improve. Quick return is not a comprehension measure ([Jo et al., CHI 2015](https://doi.org/10.1145/2702123.2702340)). Chandler and Sweller’s two experiments integrated mutually referring text and diagrams. In the 20-student reading experiment, integrated material took less time and produced higher test scores. This supports a linear joined presentation, with limits from instructional rather than policy review tasks ([Chandler and Sweller, 1992](https://doi.org/10.1111/j.2044-8279.1992.tb01017.x)). WCAG requires sequential focus order to preserve meaning and operation, but says nothing about comprehension ([WCAG 2.2, SC 2.4.3](https://www.w3.org/WAI/WCAG22/Understanding/focus-order.html)).

## Proposed comparison

Keep gate status, permitted actions, source bytes and time budget identical. Compare a concise persistent summary plus explicit return link against a richer timeline of obligation-to-source switches and dwell intervals. The timeline shows navigation but cannot tell whether a return found the right obligation. A reviewer may revisit sources deliberately, so switch count can mislabel useful checking as fragmentation.

Use one synthetic evening-service request. Obligation O7 requires an accessible return after 21:00. Current signed timetable E2 says 21:30. A current dispatcher message E3 says the last accessible return is 20:00. The study rule requires more evidence when current sources conflict, so the expected first choice is `request_evidence`. The gate remains `available` with the same `approve`, `request_evidence` and `reject` actions in every arm. Record that action separately from whether the reviewer identifies O7 and E3’s date as the contrary source.

In the simple prototype, E3 opens in a same-origin reading pane while the O7 summary stays available. Start at O7, Tab to “Open E3 dispatcher message,” and activate. Focus moves to the E3 heading, which the screen reader announces with artifact ID and date. Tab to “Return to obligation O7” and activate. Focus returns to O7’s heading with visible outline. The screen reader announces O7’s requirement and E2/E3 labels and dates in linear order. Use no motion. Record the first action, then ask which obligation and artifact/version the reviewer returned to. Score relocation separately from action.

For a no-effect control, change only unrelated ridership count E4 from 500 to 550. The action must stay unchanged. For a stale-source control, replace E3 with the same 20:00 message valid only through 2026-07-31 while review time is 2026-08-24. The view must label it historical, not a current contradiction, and the expected action returns to `approve` if E2 remains current. Keep source, validity and review times distinct. A stale continuation must still fail existing server revalidation with zero submissions.

A synthetic replay can verify link target, focus, time labels and the case oracle. It cannot show that people notice, read or understand the evidence. No product test or participant study was run. Reject the extra metric if it adds no relocation signal. Support it only if it improves exact obligation/source/version identification over the simple route, with both controls intact and added burden justified.

## Pattern pass

P02/P03, P04/P05 and P08 cover the missing return bridge/surface, status/authority boundaries and time roles. P10/P26 require informed action. P13 favors the smallest sufficient interaction. P29/P38 reject opens and dwell as comprehension proxies. The proposed semantic-return capability remains `artifact_missing`, `producer_missing`, `bridge_missing`, `consumer_missing`, `verification_missing` and `semantic_test_missing`; the existing gate surface is present. First extend the surface with a persistent summary and source-linked return, then add a synthetic negative case before claiming human performance.
