# Keep county, program, and work category on the same timeline

## Decision

Should a current county and program summary be enough to keep a policy basis current, or should a dated expansion of Public Assistance scope reopen only claims that rely on that county and work category? Use one concrete decision: whether an earlier policy analysis for permanent road repair in Swain County still has a current PA basis after FEMA adds Categories C–G.

## Confirmed sequence and limits

Tropical Storm Helene began September 25, 2024 and continued. The declaration is dated September 28. Amendment 2 was issued October 4 and published October 24. It added Mecklenburg and Swain Counties for Individual Assistance and for PA debris removal and emergency protective measures, Categories A and B. Amendment 3 was issued October 15 and published December 6. It added Swain for PA permanent work, Categories C–G, and says Swain was already designated for IA and PA A–B. [Amendment 2, 89 FR 84919](https://www.govinfo.gov/content/pkg/FR-2024-10-24/html/2024-24669.htm) · [Amendment 3, 89 FR 97020](https://www.govinfo.gov/content/pkg/FR-2024-12-06/pdf/2024-28654.pdf)

Amendment 4 is a useful mixed-scope control. It was issued October 2 and published December 6. It authorized a 100 percent federal share for PA A–B for 180 days chosen by the State within the first 270 days from incident start. Its issue date precedes Amendment 2 despite its higher ordinal number. Amendment number is not a safe event sort key, and cost share is separate from county and work-category membership. [Amendment 4, 89 FR 97052](https://www.govinfo.gov/content/pkg/FR-2024-12-06/html/2024-28617.htm)

The Data.gov catalogue describes the declaration summary as covering programs and areas and points to OpenFEMA v2. Its May 1, 2025 catalogue timestamp is not a county-row refresh. FEMA’s map is labeled “as of 12/18/2024,” a later report cut rather than amendment history. No live OpenFEMA row was used, so current row values and refresh remain unestablished. [OpenFEMA catalogue](https://catalog.data.gov/dataset/disaster-declarations-summaries) · [FEMA declaration map](https://gis.fema.gov/maps/dec_4827.pdf#page=1)

A current program flag cannot show when a PA work category entered a prior cut. The declaration is not proof that a person or project received aid. FEMA’s Public Assistance guide keeps applicant, facility, work, and cost eligibility in view. Its separate IHP summary reports registrations, program eligibility, referrals, and award amounts. [FEMA Public Assistance Program and Policy Guide v5, Chapter 8](https://www.fema.gov/sites/default/files/documents/fema_public-assistance-program-and-policy-guide_v5_june2024.pdf#page=150) · [RI-IHP dataset description](https://catalog.data.gov/dataset/registration-intake-and-individuals-household-program-ri-ihp)

## Local path and pattern pass

In `policy-engine/src/polisyos/runtime/quality/decision_basis_reissue.py`, **_member_index** admits verified intake events that are adopted institutional acts with a norm and provision. The index keys source, provision, and norm. **_members** resolves a query over the norms admitted for that source and provision. **_derive_graph** checks selected-cut coverage, records selector snapshots and deltas, and sends changed membership to dependent claims. In `policy-engine/src/polisyos/runtime/quality/published_signature_currentness.py::_review_member`, a non-unchanged revision adds **decision_basis_changed**. The existing integration test **test_institutional_query_change_reissues_only_affected_claims** exercises a generic new-member case and keeps an independent claim unchanged.

This path can replay a bound membership change, but it does not ingest or map FEMA rows to dated Federal Register categories. For this case, **producer_missing** and **bridge_missing** remain. Pattern pass P04/P05 covers status and authority, P07/P08 replay and time roles, and P01/P02 the producer-to-consumer chain.

## Rival approaches and proposed reuse

A flat current join is cheap and useful for a present-day area lookup. It loses the event and category needed to answer whether Swain PA C–G belonged to an earlier basis. It must not be used to infer that an earlier cut lacked membership.

The better fit is a query bound to dated institutional acts. Bind the exact notice and issued date, keep Federal Register publication as a distinct knowledge event, and represent county plus program and work category as separate selector membership. Preserve an operative or effective time only when the source establishes it. The generic intake and **DecisionBasisSelector** set/query path can then compare prior and current cuts and let the existing reissue and signature-currentness consumer reopen only affected claims. No new sovereign FEMA workflow is implied. FEMA retains declaration and grant authority. PolicyOS revalidates the justification it owns.

## Distinguishing replay

Compare two complete intake cuts around Amendment 3. Swain × PA C–G is the changed membership. Swain × IA and Swain × PA A–B are unchanged program controls because Amendment 3 calls them pre-existing. Mecklenburg × PA A–B is the sibling-county control from Amendment 2. Amendment 4 should change a cost-share projection, not those county/category memberships. If an issued analysis depends on Swain PA C–G, its currentness read should move to **review_required**; IA and PA A–B dependent claims should remain unchanged.

The difficult mixed state is October 15 through December 5. Amendment 3 had been issued, while its Federal Register publication was still ahead. Keep authorization issuance and public publication on separate clocks. Do not turn the publication date into an operative date or assume the public knew the amendment earlier without a bound source. The review table should show county rows, IA, PA A–B, PA C–G, each date role, and the exact notice. Give reviewers keyboard-accessible “Compare cuts,” “Open notice,” and “Review affected claim” actions with a text table equivalent to any map and no state change that depends on motion.

The recommendation is falsified if an independently verifiable OpenFEMA history already binds complete county-by-category membership to each dated amendment and the existing currentness consumer can replay that history without a new producer. The proposed replay was not run, and no live OpenFEMA row-level data was used. This is a research candidate, not an authority or eligibility finding.
