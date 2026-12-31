# An unleased voucher may still be inside the PHA’s decision window

Candidate research. No product change or product verification was made.

## Decision

At a cutoff, should the next waiting-list admission proceed because a voucher appears unleased, or should the case remain unresolved? The decision turns on arrivals and holds inside the record window, not the aggregate alone. The PHA controls voucher terms and admissions. PolicyOS can compare candidate consequences and preserve uncertainty; it cannot issue, extend, or reallocate a voucher.

## Existing path

`ParticipantResponseSpec` in `policy-engine/src/polisyos/foundry/agent_sim/world/models.py:124-158` accepts static per-region offers, availability, thresholds, groups, priorities, and one capacity. `allocate_participant_responses` in `policy-engine/src/polisyos/foundry/agent_sim/world/operators/interventions.py:29-143` checks aligned vectors, leaves unknown thresholds unresolved, and refuses a known priority tie across the last place. These checks cover only supplied rows. `policy-engine/src/polisyos/foundry/agent_sim/world/templates/spatio_temporal.py:70-123` reuses the static specification each period without event times or an intake-coverage aperture, so omitted arrivals or holds are not detected.

`TrajectoryHistory` in `policy-engine/src/polisyos/runtime/quality/policy_trajectory.py:224-247` records capacity basis, `available_at`, `complete_through`, cohorts, and commitments. `_basis` checks the selected signed history and scope and marks short-horizon censoring (`policy_trajectory.py:705-737`). `read_policy_trajectory` returns observed-through and a candidate-only authority boundary (`policy_trajectory.py:1853-1906`); `policy-engine/src/polisyos/runtime/quality/execution_handoff.py:345-379` reopens that trajectory downstream. The signature identifies the supplied history, not every possible intake row. `materials/research/policy-design/sequence.py:6-22` fixes A/B/C before comparison, showing known scarcity rather than omitted arrivals. [flight-07.md](flight-07.md) covers a compute-work frontier; this case is an external voucher lifecycle.

## Institutional evidence

GAO reports 86,862 leased against 112,234 effective HUD-VASH vouchers at FY2024 end (77.4%). Interviews describe local variation: one PHA did not expire vouchers during active search, two extended search by 60 days, and veterans described returned vouchers after failing to find a unit. Inference: the utilization ratio does not establish an individual voucher’s current state. ([GAO-26-107517](https://files.gao.gov/reports/GAO-26-107517/index.html))

Under 24 CFR 982.303, an initial term is at least 60 days; extensions follow local policy, and the term is suspended from a family’s request for tenancy approval through written approval or denial. The Administrative Plan governs local waiting-list preferences, removals, and extensions; selection follows that plan and the current list’s application time and preference data. ([24 CFR 982.303](https://www.ecfr.gov/current/title-24/subtitle-B/chapter-IX/part-982/subpart-G/section-982.303), [24 CFR 982.54](https://www.ecfr.gov/current/title-24/subtitle-B/chapter-IX/part-982/subpart-B/section-982.54), [24 CFR 982.204](https://www.ecfr.gov/current/title-24/subtitle-B/chapter-IX/part-982/subpart-E/section-982.204))

HUD separates the request for tenancy approval (RFTA), inspection, rent review, and signed tenancy documents. Its 2025 guidebook example adds nine days to a voucher term for an RFTA received May 15 and denied May 24. An RFTA starts review; it does not prove inspection, lease, or payment. ([Housing Search and Leasing Guidebook, June 2025](https://www.hud.gov/sites/default/files/PIH/documents/HCV-Guidebook_Housing-Search-and-Leasing-Chapter_June-2025.pdf#page=21), [HUD tenant guidance](https://www.hud.gov/helping-americans/housing-choice-vouchers-tenants))

HUD’s 50058 module validates submitted family records and supports reporting. HUD’s portability guidebook recommends a local processing log with RFTA receipt and HAP contract dates, while describing the log as optional. A current decision therefore needs the local event source as well as reporting data. ([Form 50058 module](https://www.hud.gov/helping-americans/public-indian-housing-systems-pic-50058), [Moves and Portability Guidebook, p. 20](https://www.hud.gov/sites/dfiles/PIH/documents/HCV_Guidebook_Moves_and_Portability.pdf#page=20))

## Same visible totals, different decisions

Suppose ten vouchers are allocated, eight leased, and two unleased; one case reaches its nominal term end and the next applicant is ready.

In world A, an RFTA arrived before term end and the PHA has not sent a written decision. The term is suspended: show `pending PHA review`, not expired. This supports a narrow status invariant; it does not prove a global funding-slot reservation or block a separately authorized issuance. In world B, a complete intake and decision history through the cutoff shows no RFTA, extension, or applicable accommodation. The adopted plan and current list determine disposition and whether capacity exists for another admission. Expiry alone grants PolicyOS no issuance authority. HUD also says failure to lease up alone cannot make the household ineligible.

The worlds are distinguished by source-bound RFTA receipt time, current written PHA decision or complete event coverage through the read time, applicable plan version, and a current waitlist snapshot with selection order and preference coverage. Preserve event time separately from ingestion time. A blank or stale report cannot establish absence.

## Interaction and test

Totals-only monitoring is cheap but cannot decide between the worlds. A central database of every household and landlord event is disproportionate. Recommend a bounded local-source read containing one opaque case reference, issue and term dates, RFTA and PHA decision events, a complete-through statement, plan version, and current list generation. Show `term active`, `RFTA pending`, `PHA decision received`, `disposition under local plan`, or `not established`; let reviewers open the source and refresh the read. Keep it keyboard operable, announce status changes, avoid color-only meaning, and use no motion for status transitions.

Replay both worlds with equal totals and capacity, changing only the RFTA and decision history. World A stays pending. World B exposes only a candidate next admission when event coverage, plan, and list are current. Remove A’s RFTA and expect `not established`, never `expired`. An unrelated voucher and unchanged capacity are controls. Falsify this recommendation if an existing served path already reads the complete event window, plan revision, and current list and recomputes this disposition.

Pattern pass: P38 catches the unleased-total proxy for expiry; P37 classifies signed `complete_through` as `institutionally_supplied`, with exhaustive intake coverage `not_established` absent a reconciled log denominator. P04/P05/P07/P08/P10 cover status, authority, rule version, time roles, and adequacy. P03/P35 cover the visible status and named denominator; P01/P02 the producer-to-consumer bridge; P13 proportionality. The arrival/hold evidence path is `absent/unallocated` in the inspected static allocation flow. Target a bounded event read and omitted-RFTA negative case, accepted only when a real consumer changes its candidate on the event and remains unresolved under incomplete coverage.
