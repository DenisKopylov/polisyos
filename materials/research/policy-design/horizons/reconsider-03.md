# Should repeated objections receive a recurrence cue?

## Decision

Should a contestability reader surface recurrence when reviewers receive repeated low value or duplicate objections? Compare the flat issue list with a small cue linking an objection to an earlier record. The cue may save repeated lookup while preserving every record, source, scope, current status and offered action.

## Observed path and gap

`CaseWorkspacePage.tsx::CaseRecordSummary` renders blockers, limitations, objections and abstentions in separate per case lists. Each row shows ID, statement, status, owner route and code. `HumanReviewQueueState.pending()` and `enqueue_review_packet()` persist packet assignments and decision refs, but the inspected route has no objection exposure history. `ClaimLedgerIndex.produce_claim_objection_candidate()` binds one review decision to a target claim and owner head. No cross case objection queue or reviewer sequence projection appeared on this path.

The missing artifact is a source bound event recording which reviewer received which objection, under which rule and evidence cut, and what action followed. The queue has no consumer for that event. A longitudinal fatigue estimate is therefore `artifact_missing`, `bridge_missing` and `surface_missing` here. [discern-06.md](discern-06.md) studies generic order effects and disposition streaks. This case follows repeated objections; rare feedback timing stays fixed.

## Evidence and competing explanations

Read directly: Ancker methods/results and limits; Embi/Leonard methods/results; the Andersson registered report; Breuning methods/results; and the Baysari abstract plus accessible methods/results excerpts. All are domain analogies.

Ancker et al. analyzed 112 primary care clinicians. Repeated same patient reminders and encounter complexity tracked lower acceptance, while general encounter volume did not. Six new reminders across 46 clinicians showed no clear desensitization trend. Repetition was only a proxy for low information value. [2017 study](https://doi.org/10.1186/s12911-017-0430-8)

Embi and Leonard analyzed the intervention arm of a trial alert study. Of 915 alerts among 178 physicians, 907 were eligible. Across 18 two-week periods, response fell from about 50% to 35%, by 2.7% per period. This one trial and EHR could not separate habituation from referral effort or changes in eligible patients. [2012 study](https://pmc.ncbi.nlm.nih.gov/articles/PMC3392862/)

A controlled study of 127 students completing 60 prescribing tasks found less alert dwell time at higher frequencies, regardless of relevance. Dwell time does not establish correctness or expert policy review. [Baysari et al., 2020](https://doi.org/10.1016/j.ijmedinf.2019.104027)

A preregistered report analyzed 231,076 judgments by 174 specialist nurses under quasi random scheduling. It found strong support for no effect on planned fatigue measures, cautioning against assuming domain general decision fatigue. [Andersson et al., 2025](https://doi.org/10.1038/s44271-025-00207-8)

Reviewer mix matters. In APSR invitations, 14.1% of recorded declines cited review load, rising to 38.9% when “too busy” was included. Acceptance varied by subfield and method. These invitation decisions say little about repeated review quality. [Breuning et al., 2015](https://doi.org/10.1017/S1049096515000827)

## Minimal cue and boundary

Keep flat rows as the baseline. Link records only when target claim, jurisdiction and audience, rule version, effective and known times, source set, evidence digest and prior disposition resolve to the same basis. Preserve submitter identities and evidence links inside a group. Text similarity, a repeated label or a prior advisory disposition cannot establish duplication. Missing, stale or changed fields leave separate rows with the relation unresolved.

Show current and binding status first. A keyboard operable “See prior occurrence” disclosure reveals the earlier source, scope, disposition and times. Retain every child row. A current binding veto stays standalone with its existing actions. New evidence or a rule revision dissolves the link. The cue stays advisory and cannot change gate status or actions. Use textual status and screen reader labels, preserve focus, and omit motion.

Alertmanager v0.28.1 is a narrow OSS example. `processAlert()` groups by configured label fingerprints; `TestGroups` verifies two alerts sharing alert name, service and cluster remain two child alerts in one group. It groups notifications while retaining members. Policy objections need a stricter key and visible children. [Pinned source](https://github.com/prometheus/alertmanager/blob/v0.28.1/dispatch/dispatch.go#L1774-L1801) · [Behavior test](https://github.com/prometheus/alertmanager/blob/v0.28.1/dispatch/dispatch_test.go#L2393-L2486) · [Alertmanager 0.28 grouping](https://prometheus.io/docs/alerting/0.28/alertmanager/#grouping)

## Distinguishing replay

A synthetic sequence contains eight repeats of one advisory objection under claim A, rule `r7`, evidence digest `X` and a signed prior disposition. Item nine has the same sentence but a new population, rule `r8`, fresh evidence and a binding veto. The flat view shows nine records. The cue may link only the first eight. Removing a ref or changing `known_at` dissolves the link. The negative control uses eight distinct advisory objections matched for length and adjudicated difficulty, with the same queue size and actions. Repeat at 10 and 20 items with the same reviewer role and feedback timing to separate repetition from workload. A held out case family and stale predecessor check transfer and currentness. Report binding veto misses, advisory false escalation, coverage, scope, action changes and time to justified response separately. Rendered is not read.

This is a proposed record based longitudinal analysis plus automated semantic replay. It needs reviewer, event, scope, rule, evidence, disposition and complete queue denominator data, absent from the inspected path. No human study, product test or implementation was run. The cue fails if a new scoped objection is grouped, an advisory becomes a blocker, coverage changes or binding veto misses rise. Collapsing same text into one row would backfire by hiding new evidence or independent reasons.

Pattern pass. P02/P03 cover bridge and surface. P04/P05/P26 protect status, authority and responsibility. P07/P08 bind rule and time. P09 requires a warning owner. P10/P13 require semantic value at proportionate cost. P14 protects independence. P35 requires a complete denominator. P37/P38 require a resolved predicate and exact case distinction. The measured reviewer effect remains `semantic_test_missing`.
