# Remove only the exposure warning after complete source delivery

## Decision

Clear a gate reason that says required evidence was not exposed only after exact bytes complete delivery under the current signed session. Keep substantive warnings, such as a conflict, stale basis, or contested claim, until their evidence owner resolves them. Do not add a comprehension checkbox or gate.

## Confirmed path

`HumanDecisionExposureSession` and `HumanDecisionExposureAuditEvent` in `policy-engine/src/polisyos/runtime/http/services/human_decision_contracts.py` bind the source digest to tenant, run, reviewer, request, basis, presentation contract, renderer/version, channel, representation, verifier epoch, and validity interval. The event records digest, byte count, multiplicity, time, and receipt ref. `routes/human_decisions.py::_ExactExposureResponse.__call__` completes that receipt only after one exact terminal byte frame passes the ASGI send callable. It proves transport at this boundary. It cannot prove a browser paint, attention, or understanding.

`human_decisions.py::_exposure_binding_issues` resolves signed events and checks actor/request/basis/session/epoch, digest, time, and required multiplicity. `resolve_gate_response` projects reasons and offers submission only for `available`; its `operational_authority` is false. An empty trail yields `DS9-MANDATE-NOT-SHOWN`, `DS9-EVIDENCE-NOT-OPENED`, and `DS9-RUBBER-STAMP`. Complete exact receipts remove their corresponding exposure blockers. Duplicate requirements need matching receipt multiplicity, and extra receipts are rejected. Tests include `test_human_decision_rubber_stamp_without_mandate_or_evidence_is_blocked`, `test_available_gate_response_exposes_server_resolved_submission_binding`, and exposure-coverage cases in `policy-engine/tests/unit/runtime/http/test_human_decision_service.py`. These are source observations; I did not run tests.

`HumanDecisionRecord` stores the separate human action and receipt refs, with PolicyOS custody signing the record rather than claiming the institution’s act. `operator_comprehension.py::score_trials` is a separate synthetic diagnostic that fixes `human_comprehension_established` to false; its test rejects promotion of that field.

## Prior work and recommendation

`reviewui-00.md`, `reviewui-01.md`, and `reviewui-02.md` already separate position, acknowledgement, exact gate binding, and understanding. `reviewui-07.md` keeps review telemetry advisory. `followup.md` separates receiving an answer from using it or changing a recommendation. `interactions/refute-00.md` asks whether a new source addresses the same question before changing a claim. This case pins the receipt-to-warning transition.

A whole-warning auto-dismiss on source open is simple, but could erase an unrelated objection. Reuse the gate’s exact exposure predicate and let the warning’s existing owner resolve substantive issues. The exposure event has no warning ID or claim-disposition field. A general warning-to-receipt closure is therefore `bridge_missing` in this inspected path.

Keep issue, affected source/version, current status, and permitted action before the source link. Label the action `Open required evidence` with the source name and version. After receipt completion, announce `Required evidence delivered; review remains open`, preserve keyboard focus, and use text plus shape for status. No motion is needed. The existing revalidated submission remains the decision action.

## Distinguishing synthetic replay

One signed session requires mandate `M1` and evidence `E1` for request `Q1`, basis `B1`, reviewer `R1`. At 10:00, no events means all three exposure blockers. At 10:01, complete the exact `M1` response. Re-resolve and require only `DS9-MANDATE-NOT-SHOWN` to disappear; evidence-not-opened and rubber-stamp remain. At 10:02, complete exact `E1`. Exposure blockers disappear. If no other reason exists, status is `available`, but no decision record exists until the reviewer separately acts. A `contested` warning about `E1` remains visible.

Change `E1` bytes to digest `E2` and issue a current session requiring `E2`. The old receipt remains in the trail but cannot cover `E2`; the gate stays blocked until exact `E2` delivery. As an unrelated control, change a display-only metric label outside `Q1` and its required artifacts. Status and receipt coverage must stay the same. Verify API readback and keyboard/screen-reader announcement, not only a screenshot. This deterministic replay is proposed and unrun; no people are involved.

## Evidence and pattern pass

I directly read current 45 CFR 46.116(a)(2)–(5), the 2016 OHRP/FDA electronic-consent Q&A on time to consider, questions, and optional comprehension checks, and the 2024 WMA Declaration of Helsinki §§23 and 26. The Common Rule is a U.S. human-subjects research regulation. HHS marks its eIC guidance non-binding and predating the revised 2018 Common Rule. WMA asks researchers to ensure understanding for medical research, but does not prescribe a universal scored test. These scopes do not grant PolicyOS authority to certify understanding in public-policy review. [45 CFR 46.116](https://www.ecfr.gov/current/title-45/subtitle-A/subchapter-A/part-46/subpart-A/section-46.116) · [HHS/FDA eIC Q&A](https://www.hhs.gov/ohrp/regulations-and-policy/guidance/use-electronic-informed-consent-questions-and-answers/index.html) · [WMA Declaration of Helsinki 2024](https://www.wma.net/policies-post/wma-declaration-of-helsinki/)

I read PubMed abstracts, not full methods or appendices, for Taylor et al.’s 2021 randomized study across six clinical trials and a 2015 simplified-consent trial. Taylor et al. assessed understanding after exposure: 284 people were randomized, 273 assessed; the video arm scored better than standard consent (p=.020), while a fact sheet did not. The 2015 trial reports better objective and subjective understanding for a simplified consent form in a cancer-trial setting. These studies show that presentation can affect measured understanding. They do not support inferring it from a delivery receipt or transferring a score to policy reviewers. [Taylor et al., 2021](https://pubmed.ncbi.nlm.nih.gov/33892597/) · [Simplified consent trial, 2015](https://pubmed.ncbi.nlm.nih.gov/25701156/)

WCAG 2.2 §4.1.3 supports announcing a status without moving focus; it does not determine the warning’s substantive meaning. [WCAG 2.2, 4.1.3](https://www.w3.org/TR/WCAG22/#status-messages)

Pattern pass: P04 keeps exposure, review, and decision status distinct; P05/P37 keep receipt purpose scoped and independently reconciled; P09 assigns warning closure to its owner; P10 rejects checksum-as-understanding; P13 weighs extra review mechanisms against cost. Falsify this recommendation if an existing consumer binds each warning to its owner’s current predicate and closes only exposure-specific warnings, or if valid byte coverage leaves an exposure reason while the unrelated control changes status.
