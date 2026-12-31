# Pause one claim in review while keeping its status honest

*Candidate note. Replay is synthetic and unrun.*

## Decision

Give a participant a “Pause this claim for this review” action. It withholds that assertion and verified dependent assertions from the active review projection, while an independent claim stays discussable. An appointed owner clears the hold for the unchanged edition or routes a substantive concern through claim review. The request changes no truth, job execution, workspace availability or published signature.

## Confirmed path and missing link

`scientist/evidence/claims/lifecycle.py::ClaimLifecycleEvent` stores append-only actions including `REVIEW_REQUIRED`, `MARKED_STALE`, `INVALIDATED` and `REISSUED`, with actor, reason, evidence refs, `occurred_at` and `effective_at`. `validate_claim_transition` bars silent downgrade of a publishable claim. `scientist/validation/claim_support.py::evaluate_claim_support` derives support from evidence predicates. Neither consumes a participant’s display request.

`runtime/quality/decision_basis_reissue.py::_derive` consumes verified institutional intakes and a registered dependency graph, then emits affected and unchanged claim IDs. `_successor_ledger` checks the verified successor, unchanged claim denominator, affected-only differences and evidence bound to the current intake. The claim-head owner persists a verified lifecycle bridge. `published_signature_currentness.py` marks a changed signature `review_required`. `run_paper_projection.py` can project a noncurrent run basis by withholding the whole deck. This path handles substantive correction custody. It does not implement a review-only pause.

`posture.py::_claim_rows` hashes a subject into `claim_id`. `ClaimRecord` stores text and evidence refs without a per-claim digest, so the ID is not a finding fingerprint. Bind a request to the exact claim record in a content-addressed head/ledger and its dependency closure. An unrelated claim edit should not stale the hold when this record and its dependents are unchanged.

`runtime/http/services/review_collaboration.py::ReviewCollaborationHub` accepts only `review.cursor`, `review.lock` and `review.presence`, with in-memory state and no durable claim issue or projection effect. The missing link is a persisted participant request and authorized owner disposition bound to the exact claim edition and dependency closure, consumed by the review projection.

## Options and interaction

Mapping every request to `ClaimLifecycleAction.REVIEW_REQUIRED` or `BLOCKED` makes an unverified objection look substantive and risks broader currentness gates. Prefer a separate review-scoped presentation issue. Use claim lifecycle only when verified evidence changes the claim.

Record the review ID, requester and current review permission, reason and optional evidence ref, claim ID and digest, head/ledger refs, and resolved transitive dependencies. The owner clears the hold for that edition or opens substantive claim review. A changed claim, evidence or dependency basis makes an old resolution stale. Unresolved dependency membership must remain visible, with dependent conclusions limited. A requester’s list cannot establish closure.

Show “held from current review,” requester, time, reason and affected assertions on the claim card. Keep independent claims navigable. Use a keyboard-operable button, labels independent of color, and status announcement without stealing focus. Floor-time stays a speaking-turn control. Release previews and captions stay versioned snapshots. A verified public correction keeps the original record and uses custody/reissue authority.

Toyota describes a stop cord lighting the andon to call the person in charge, and its virtual plant tour says work resumes after resolution. This is a production-quality signal and owner response, not evidence about policy claims or their publication authority. [Toyota Production System](https://global.toyota/en/company/vision-and-philosophy/production-system/?region=japan) · [Toyota Virtual Plant Tour](https://global.toyota/en/company/plant-tours/production-system/)

GitHub limits conversation resolution to the pull-request author or repository writers. An optional protected-branch rule makes every unresolved PR comment block merge. The explicit resolver role is useful, while its PR-wide gate would block unrelated claim discussion. [GitHub resolution permissions](https://github.blog/changelog/2018-09-18-conversation-resolution-permissions/) · [GitHub protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)

Crossref recommends preserving an original and linking a separate notice for editorially significant corrections. Its DOI relations do not resolve claim dependencies. [Crossref registering updates](https://www.crossref.org/documentation/register-maintain-records/maintaining-your-metadata/registering-updates/)

## Three-claim trace and controls

At H17 the review contains three claims. **A** estimates a 15-minute pilot reduction in median wait. **B** recommends expanding to three routes based on A. **C** independently estimates cost below $600,000. A participant flags A because its source period may be wrong. Hold A and its registered dependent B from current assertion in this review. Leave C visible and discussable. Do not block the job or run.

Before owner resolution, a verified correction and H18 change A to 4 minutes. Reject a resume bound to H17. A and B stay held until the owner reviews H18 and uses lifecycle/reissue if needed. C stays unchanged. A wrong-route correction absent from the dependency graph must leave all three claims unchanged. If the A→B edge is genuinely removed, B becomes discussable. If dependency evidence disappears and membership is unresolved, keep B limited. B held after verified edge removal means the consumer followed a stale list. Hiding C means an overbroad workspace veto.

WCAG recommends announcing status changes programmatically without needlessly moving focus. [W3C Status Messages](https://www.w3.org/WAI/WCAG21/Understanding/status-messages)

Prior notes: `interactions/interruption-00.md` covers stale actions after live updates and `studio-04.md` exact candidate review. `appeal-00.md` and `frontiers-03.md` cover claim correction and public custody. `followup.md`, “Old basis after correction,” shows delivery is not readback. The synthesis asks reviewers to identify the changed basis and assertion to remove. This case adds a review-only hold, separate from release rendering and speaking turns.

**Pattern pass.** P01/P02 identify the request-to-projection bridge. P03/P04/P05/P09 cover composed status, authority purpose and warning ownership. P07/P08 require replayable versions and distinct times. P10/P26/P32 guard semantic adequacy, human mandate and evidence admission. Missing labels are `artifact_missing`, `bridge_missing`, `surface_missing` and `semantic_test_missing`. No user study was run. Falsify this proposal if an existing production path binds authorized resolution to the exact claim and dependency closure, preserves unrelated discussion, rejects stale resolutions and keeps public correction on its custody route.
