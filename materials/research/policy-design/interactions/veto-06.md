# A formal objection can remain visible after an institution overrules it

## Decision

When an institution overrules a minority objection, PolicyOS should record that process outcome and assess the surviving reason against claims in scope. A veto gate gives one objector authority over unrelated claims. A passing badge erases an unresolved reason. Keep the external disposition separate from PolicyOS claim status.

## W3C rule and cases

The W3C Process in force for the 2024 cases lets any individual file a reasoned Formal Objection against a named decision. The Team first tries consensus. The Council may overrule an objection while accepting some arguments, and its report records a rationale and recommendations, along with any Minority Opinion. [W3C Process, 3 November 2023, §§5.5–5.6](https://www.w3.org/policies/process/20231103/)

One Member formally objected to adding the Digital Credentials API to the Federated Identity Working Group charter. Another organization supported the concern without filing an objection. The Council report lists 16 participants and says the decision was by consensus, with no ballot tally. It overruled the objection and let the charter proceed as proposed while agreeing the technology could cause the described harms. It recommended mitigation and further participation, and limited its ruling to chartering, leaving later objections about deliverables open. [Team report](https://www.w3.org/2024/10/team-report-fedid-wg-fo.html) · [Council report](https://www.w3.org/2025/02/council-report-fedid-dig-cred.html)

The Privacy Working Group charter shows a decision changed to resolve objections. Two organizations objected to a “Privacy Labels and Declarations” deliverable, with other organizations supporting its removal. Pull request #46 removed it. Both objectors agreed and withdrew their objections. The report separately routes an antitrust concern to the Board as policy owner. The Team recommended overruling it, while the objector said implementation remained incomplete. That report is a Team recommendation, not a final Council disposition. [Team report](https://www.w3.org/2024/07/team-report-privacy-wg-fo.html) · [merged charter change](https://github.com/w3cping/administrivia/pull/46)

Loomio’s open-source workflow separates poll responses from an outcome statement. Its poll model can require reasons for disagreement or blocking. Its outcome model stores a rich-text statement and versions edits. Its guide asks groups to review dissent reasons before writing the outcome. This is a software precedent, not institutional authority. [Loomio consensus workflow](https://www.loomio.com/docs/en/user_manual/polls/proposals/consensus) · [poll code](https://github.com/loomio/loomio/blob/master/app/models/poll.rb#L1) · [outcome code](https://github.com/loomio/loomio/blob/master/app/models/outcome.rb#L1)

## PolicyOS path

`runtime/quality/consultation.py::build_consultation_record` accepts objections and response reasoning. `validate_consultation_record` checks whether an unresolved high-severity objection ID appears in the response list. It does not verify the response rationale or bind it to the same decision edition. `ParticipationProvenanceRecord` carries dissent and a response reference, but `projection_semantics.py::_normalize_participation_row` drops both. The inspected dashboard packet summary omits the participation rows.

`AvailableRunPaperCase.objections` and `RunPaperObjection` carry verified source bindings and internal statuses such as `open`, `resolved`, and `accepted_as_limit`. `CaseWorkspacePage` and `RunReportPage` show statement, status, owner, and code, but not the source binding or external disposition. The path can show a PolicyOS issue, not that an external council overruled it while retaining its reason as an active concern. For this use the inspected gaps are `artifact_missing`, `bridge_missing`, `verification_missing`, `surface_missing`, and `semantic_test_missing`.

Extend the claim-bound consultation and run-paper path. Bind the original reason, exact decision edition, institution-issued disposition, rationale, scope, and affected claim versions. Keep source status such as `overruled` separate from claim status such as `limited` or `contested`. Treat external disposition as `institutionally_supplied` until its source resolves and content-binds. Show claim and scope first, then process status, date, and links to the objection and decision report. Use text states and keyboard-accessible links. A separate council interface is unnecessary if the current view exposes this trace. The inspected view does not, so the smallest extension is a projection change.

## Distinguishing replay

Replay synthetic evidence for the Federated Identity charter. With the exact Council report, the charter decision remains in force and the privacy and agency concerns remain visible as mitigation work. If threat-model evidence is missing or stale, do not advance a related policy claim from the Council’s overrule. A mismatched Council report makes only the affected claim `not_established`. Keep unrelated claims and the historical charter edition unchanged.

Use the Privacy Labels change as a control. The exact merged charter edition and documented withdrawals can resolve those objections. Change only the disposition to “overruled with concern retained.” Require the rationale and claim reaction to change while the charter’s process status stays accurate. The recommendation fails if an overrule alone makes the risk claim publishable, if one objection blocks unrelated claims, or if a stale source reads like a resolved one.

Pattern pass: P01/P02 for the bridge, P03 for source visibility, P04/P05 for status and authority, P08/P09 for time and follow-up, P10/P22 for response and legitimacy, and P32/P37/P38 for resolved evidence and proxy checks. This narrows [voice-04](voice-04.md), [voice-07](voice-07.md), [appeal-00](appeal-00.md), and [meaning-06](meaning-06.md). The synthesis has no formal-objection case. Source review only. No product tests, builds, or live-service interactions were run.
