# A common cutoff should close one exact review packet

**Decision.** Use one institution-authorized UTC cutoff per exact review packet, bound to packet, claims, evidence edition, rule version, and required slots. Reviewer due dates support staffing and reminders. A signed extension applies to every open required slot. Preserve late responses with subject and times, but they do not change coverage or claim state automatically. The appointed claim owner controls reopening. A material basis change requires a fresh packet and clock. Missing slots mean partial coverage. Silence is never a vote.

## Confirmed path and missing link

`HumanReviewPacket` has optional assignment `due_at`. `human_review/queue.py::assign_review` leaves it unset. `human_review/admission.py::_validate_reviewer_assignment` checks role and completion, not a packet-wide cutoff.

`ClaimObjectionAppointment` in `scientist/evidence/claims/owner_events.py` is institution-signed for one reviewer, packet, decision packet, claim, and valid interval. `produce_claim_objection_owner_event` persists a candidate event with the exact ref and hash of the already signed decision, plus `decided_at` and `recorded_at`. `ClaimLedgerHeadOwner.append_verified_claim_objection` rechecks appointment and packet at admission. Applying it appends only `REVIEW_REQUIRED` to the target claim. A signed reject or rerun request does not settle the policy claim. `test_signed_claim_objection_advances_only_the_exact_claim_and_replays` shows a public limitation with its sibling unchanged. `test_claim_objection_rechecks_appointment_at_admission_and_keeps_exact_replay` shows expiry blocks a new effect while accepted history replays idempotently. Inspected, not run.

`PublishedSignatureMember.review_due_at` in `runtime/quality/published_signature_currentness.py` derives per-signature due times. `_review_member` recomputes from selected cut, source coverage, duty, and basis revision. `execute_published_signature_currentness` persists. `read_published_signature_currentness` replays. `make_public_signature_observation_reader` projects to the public owner. `test_two_public_releases_keep_exact_history_across_gap_expiry_and_handoff` covers two due times and a source gap. This is signed-claim freshness, not a reviewer response clock.

The cutoff path is missing. It needs persisted cutoff and per-slot closeout (`artifact_missing`), a bridge to the current claim owner (`bridge_missing`), and mixed late, stale, partial, and rerun semantics (`semantic_test_missing`).

## Evidence and alternatives

The Administrative Conference recommends consistent late-comment policy, reply periods, and record refresh after material change, while cautioning against deeming comments stale by time alone ([ACUS Recommendation 2011-2](https://www.acus.gov/document/rulemaking-comments)). The Federal Register guide treats comments as record evidence rather than an up-or-down vote, and new issues can prompt a supplemental proposal ([The Rulemaking Process, pp. 5–6](https://uploads.federalregister.gov/uploads/2013/09/The-Rulemaking-Process.pdf#page=5)). Both are U.S. precedents.

A Discovery Stack pilot found one late reviewer often drove delay, though most reviewers were near their promised timelines. It covered 18 manuscripts and notes sample limits ([PLOS Biology pilot, Fig. 9](https://journals.plos.org/plosbiology/article?id=10.1371/journal.pbio.3003986)). An ASCO congress pilot compared 14- and 21-day windows. The longer window reduced late reviews from 27% to 22%, while median submission time rose from 13 to 19 days, and reviews averaged 11.1 days past due. Different-year, single-journal cohorts cannot set PolicyOS’s duration ([Gunn et al.](https://peerreviewcongress.org/abstract/results-of-testing-the-gold-standard-2-week-reviewer-deadline)).

Airflow 2.10.5 separates task execution timeout from a sensor’s total timeout, which retries do not reset ([TaskInstance source](https://github.com/apache/airflow/blob/2.10.5/airflow/models/taskinstance.py#L3438-L3475), [timeout example](https://airflow.apache.org/docs/apache-airflow/2.10.5/core-concepts/tasks.html#timeouts)). GitHub dismisses approval when a commit changes the reviewed branch under stale-review dismissal rules ([required-review behavior](https://docs.github.com/en/pull-requests/how-tos/review-pull-requests/approving-a-pull-request-with-required-reviews)). Both bind decisions to a subject and clock.

The rival gives each reviewer independent deadlines with rolling extensions. It accommodates scarce specialists, but close time and coverage drift with arrivals, and reviewers may see different evidence editions. Prefer one common cutoff with a signed extension before closure. Keep reviewer due dates as scheduling data.

## Two arrival cases

1. Freeze P7 at evidence edition 4 with three required slots and a day-10 cutoff. Slot A objects on day 4. Slot B approves on day 9. Slot C requests a rerun on day 12 while its signed appointment remains valid through day 14. At day 10, proposed coverage is `partial`, two of three slots. Preserve C’s response, decision time, and receipt time. If the appointed owner accepts a material objection, the exact claim can enter `review_required`. P7’s coverage remains 2/3. A rerun starts P8 with refreshed evidence and a new denominator.
2. P7’s source changes materially on day 6. An acknowledgment on day 7 records receipt. After the owner verifies the correction changes P7’s basis, the affected claim enters `review_required` and a new packet starts against current evidence. P7 responses remain historical and do not cover P8.

Reviewers see packet version, common cutoff, assignment state, and late-response route. The owner sees the frozen roster and pending, complete, cancelled, and late slots. Public readers see the affected claim’s scoped limitation. The institution supplies the act. PolicyOS records and projects its claim-specific consequence.

## Distinguishing replay and falsifier

Replay synthetic P7 with three roles and responses on days 4, 9, and 12. Compare a common day-10 cutoff with extension only for the slow slot. Record denominator, evidence seen, accepted coverage, elapsed time, and claim state. An early control with all replies by day 9 should have the same complete coverage and state under either schedule. Change only the source on day 6 in another arm. Both schedules must require review of the new subject.

Falsify the recommendation if reviewer-specific windows give higher verified coverage with no extra elapsed time, cross-version approvals, or denominator changes after replies arrive. Also falsify it if a common cutoff repeatedly excludes a required specialist without improving comparability. No replay was run. No people or live cases were involved.

## Pattern pass

P03 covers reviewer and public projections. P04/P05 separate status from authority. P07/P08 bind rule and time roles. P09 owns expiry and extension. P10/P35 require semantic adequacy over a frozen denominator. P13 limits process cost to decisions it can change. P37 grounds the roster and material-change predicate. Negative controls are early complete coverage, acknowledgment without a signed decision, an unchanged subject after expiry, and an unchanged sibling claim.
