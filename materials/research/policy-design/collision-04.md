# Early invalidation and the public view of a signed record

## Finding

A scheduled review window is useful as a limit on how long a signature may go without rechecking its custody. It should not make a claim look current after a verified, claim-specific change has already made its basis stale. The public record should keep its signed history, while its *current* view can be withdrawn or marked for review before the scheduled date.

This needs more than a generic “new information arrived” trigger. A confirmed successor decision or trusted basis reissue should immediately invalidate only the claims and aliases bound to the changed basis. A credible but unverified alert may require review while the older signature remains valid evidence of what was issued. It should not acquire the same semantics as a confirmed withdrawal.

## External practice

- [ICMJE guidance on expressions of concern and retractions](https://www.icmje.org/recommendations/browse/publishing-and-editorial-issues/scientific-misconduct-expressions-of-concern-and-retraction.html) says retracted articles should remain in the public domain, be clearly marked as retracted, and be linked to the notice. This separates immutable publication history from current reader-facing status.
- [PubMed’s XML guidance](https://www.ncbi.nlm.nih.gov/sites/books/NBK3828/#pubmedhelp.How_should_I_submit_citations_for_errata_retractions_and_comments) gives explicit relation types for errata, retractions, expressions of concern, and updates. When the original identifier is supplied, PubMed creates a two-way link when the notice becomes available. A correction and a full retraction therefore need different effects.
- [Crossref Crossmark](https://www.crossref.org/documentation/crossmark/) puts a current-status control beside content, including in PDFs. Participating publishers commit to promptly registering corrections, retractions, and other updates, with the same control across HTML, PDF, and ePub. This addresses readers who saved an older copy.
- [Cochrane’s current living-review handbook](https://www.cochrane.org/authors/handbooks-and-manuals/handbook/current/chapter-21) describes frequent evidence searches, generally at least every three months, and periodic inclusion and communication of newly relevant evidence. It supports adaptive review cadence and explicit status communication, while showing that each discovered item does not instantly rewrite a synthesis.
- The open-source [retraction R package](https://github.com/choxos/retraction) checks identifiers against multiple sources, returns match confidence and dates, records disagreements, and distinguishes retractions from corrections, expressions of concern, and reinstatements. Its useful reusable pattern is multi-source reconciliation with uncertainty exposed. It is a detection tool, not an authority that can withdraw a publisher’s record.

## PolicyOS code and test

In `policy-engine/src/polisyos/runtime/quality/published_signature_currentness.py`, `_review_member` checks an exact decision-basis reissue and can produce `review_required` before `review_due_at`. In contrast, `policy-engine/src/polisyos/scientist/governance/continuous/governed_public_record.py`, `_alias_signature_status_is_current`, returns true before the signed review window ends without consulting that currentness observation. As a result, an affected alias may remain discoverable as current after a binding reissue has already been observed.

The closest existing tests are `policy-engine/tests/unit/scientist/governance/continuous/test_governed_public_record.py::test_public_alias_withdraws_stale_head_but_keeps_signature_as_history` and `policy-engine/tests/integration/runtime_quality/test_published_signature_currentness.py::test_two_public_releases_keep_exact_history_across_gap_expiry_and_handoff`. The first checks expiry and historical readability. The second exercises the public reader, currentness observations, and a review boundary. Neither appears to test a trusted, claim-bound basis change *before* that boundary.

## Small discriminating test

Start with two published records and aliases, A and B, both before their review dates. Submit a trusted basis reissue for the exact packet and claim bound to A. The current public lookup for A must stop presenting the old signed record as current or return an explicit review-required status. Reading A by its immutable record ID must still verify the original signature and expose the historical document. B must remain current. A warning or unbound reissue must not withdraw A as though a confirmed successor existed. At the scheduled review date, preserve the existing refusal for missing or incomplete custody evidence.

This test establishes selective invalidation, scope, and history semantics in the existing producer-to-reader path. It does not claim the consumer UI or API currently exposes a distinct early-review status. Relevant pattern risks are P04, P05, P08, P09, P32, P37, and P38.
