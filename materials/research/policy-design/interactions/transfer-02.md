# Transfer 02 — Catching wrong-case actions between legitimate workspaces

## Decision

Decide whether to place a case and run identifier beside each offered human-decision action or require an exact match before submission. Recommend testing a persistent text identifier first while keeping the existing server gate. Add a matching step only if a prospective benchmark shows enough additional prevention to justify its time and cancellation cost. This concerns choosing the intended case among valid workspaces. It does not grant PolicyOS new decision authority.

## Confirmed path

`CaseWorkspacePage.tsx::CaseRecordSummary` renders `case_record.case_id` above the human-decision area. `AuthorizedCaseWorkspace` derives `currentCaseId` and forwards it through `HumanDecisionWorkspace` to `HumanDecisionPositionsPanel`. The submit handler does not use it.

Before POST, `HumanDecisionWorkspace` checks the current authorized actor scope, replays the gate from its continuation, confirms the fresh packet’s `run_id` and unchanged continuation, then builds the mutation from the fresh packet’s offered actions and modes. `fetchHumanDecisionGate` also checks that the response matches the requested run and selector. This is a real stale-data, auth-scope, and run-binding interlock.

`HumanDecisionGate.tsx` creates action buttons from `submission.allowed_decisions`, but puts no case ID beside those actions. Full packet facts are behind a collapsed disclosure. If the operator meant A but opened a valid same-authority twin B where the same action is allowed, these checks can all pass for B. That is a wrong-object interaction, not an API authorization bypass. A disallowed use on the correct case is a separate error class.

## Evidence and competing approaches

In an eye-tracked simulation of ten charts with 25 clinicians, only 2/25 noticed a wrong birth date, 1/25 a misspelled surname, and none checked a medical-record number before selection. A present identifier may go unread. [Henneman et al., “Providers do not verify patient identity during computer order entry”](https://pubmed.ncbi.nlm.nih.gov/19086323/)

Adelman et al.’s three-arm randomized trial compared an ID-verification alert with identifier re-entry. Re-entry had lower odds of retract-and-reorder events than the alert, OR 0.60 versus 0.84 against control. That measure catches promptly corrected wrong-patient orders and had 76.2% positive predictive value, so it is a near-miss proxy rather than a complete measure of mistaken intent or harm. [Adelman et al., “Understanding and preventing wrong-patient electronic orders”](https://pubmed.ncbi.nlm.nih.gov/22753810/)

A later multisite randomized study compared a passive photo in the EHR banner, a photo in an interruptive alert, both, or neither. Each photo arm reduced wrong-patient order sessions versus control, while differences between photo arms were not significant. This supports testing persistent cues but does not establish that text identifiers behave the same way. [Adelman, AHRQ Final Report on patient photographs in EHRs](https://digital.ahrq.gov/ahrq-funded-projects/providing-evidence-and-develop-toolkit-accelerate-adoption-patient/final-report)

A mandatory verification dialog with a 2.5-second delay reduced measured errors by 30% immediately and 24.8% after two years. The mean viewing time was 4.2 seconds, yet the accumulated clinician time was about 1.5 hours per intercepted event. Measure friction alongside safety. [Green et al., “Intercepting Wrong-Patient Orders”](https://pmc.ncbi.nlm.nih.gov/articles/PMC4447590/)

## Candidate interaction and boundary

Place the stable route run ID and the case ID when available immediately above the offered actions, and include that object context in the accessible action-region name. Keep server-offered actions and modes unchanged. Use text rather than color and add no motion. If identity data are stale or unavailable, do not carry a prior case label forward. A future matching dialog would name the exact object and action, distinguish confirm from cancel, and return focus on cancellation. The existing fresh gate remains the authority check. A cue or confirmation cannot make an unoffered action admissible.

## Distinguishing experiment and falsifier

Build a sealed synthetic pair with distinct case/run IDs, identical role, policy version, and gate status, and an offered `request_evidence` action in `ordinary` mode. Give A and B different required evidence refs so the selected object determines which obligation the request addresses. Compare the existing surface, persistent identity, and exact-match confirmation. In the wrong-case twin, the task names A but the route is switched to B; the same action remains allowed on B but addresses B’s evidence obligation. In the control, the task names B and B is open, so its allowed action must remain accepted. Add a separate correct-case, unoffered-action case to score wrong permitted use independently.

Bind task target, displayed identity, action attempt, confirmation or cancellation, interlock result, response, receipt, and time to one synthetic trial. Score wrong-object attempts and commits separately from wrong-use attempts and commits. Measure time to correct action, added time, cancellation, blocked attempts, and correct-case acceptance with per-cell denominators. A hard stop that blocks every attempt is not evidence of comprehension. No operator study was run. INT-R3 still leaves comprehension and actionability not established.

Falsify the persistent cue if it does not reduce wrong-case attempts or commits against baseline, or materially lowers correct-case acceptance. Falsify the extra matching step if it adds little prevention after the cue while increasing time, cancellations, or wrong-action retries. A synthetic negative/e2e check should first prove that the case-switched twin and wrong-use control produce distinct recorded outcomes. That check cannot establish that people notice the identifier.

## Pattern pass

P03 applies to identity beside the action. P05 keeps a display cue outside the authority grant. P10 requires a semantic wrong-case twin. P26 keeps the human’s actual choice visible in the decision record. The action capability is wired. The comprehension benchmark remains absent/unallocated under INT-R3, with `semantic_test_missing` for wrong-case discrimination and `surface_missing` for action-adjacent identity.
