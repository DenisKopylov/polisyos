# Keep one Matatiele address tied to its boundary edition

## Decision

Should a jurisdiction claim use the current address label or replay one location against dated maps and the legal timeline? Recommend replay. A current-label lookup is cheaper but loses historical and suspended states.

## Confirmed record

On 27 February 2006, the Constitutional Court rejected the main claim that Parliament had usurped the Municipal Demarcation Board’s role. It left procedural issues open and allowed the March elections to proceed. [Matatiele I judgment](https://www.saflii.org/za/cases/ZACC/2006/2.html).

From 1 March 2006, the Twelfth Amendment and the 2005 Repeal Act moved the former Matatiele Local Municipality, code KZ5a3, from KwaZulu-Natal to the Eastern Cape. The new municipality joined Alfred Nzo and included Maluti and surrounding areas. The June 6 budget speech reports that KZN was still administering the 24 Matatiele schools under a mutual arrangement scheduled through the end of June. It does not establish actual handover completion. [Eastern Cape budget speech](https://www.gov.za/news/m-matomela-eastern-cape-education-prov-budget-vote-200607-06-jun-2006).

On 18 August 2006, the Court found that KwaZulu-Natal’s legislature had failed to facilitate participation required by sections 118(1)(a) and 74(8). It declared invalid the Act portion transferring the former KZ5a3 area and the corresponding Repeal Act portion, then suspended both declarations for 18 months. Although immediate invalidation would have undone the March elections, the Court suspended its order. [Matatiele II judgment](https://www.saflii.org/za/cases/ZACC/2006/12.html). In October, the KZN Legislature said the Acts remained in operation during the suspension. [KZN Legislature account](https://www.gov.za/news/kwazulu-natal-legislature-constitutional-court-judgement-matatiele-19-oct-2006).

The Constitution Thirteenth Amendment Act 23 of 2007 and Cross-boundary Municipalities Laws Repeal and Related Matters Amendment Act 24 of 2007 were assented to on 13 December and published on 14 December. The Constitution Act replaced provincial map schedules. The Repeal Amendment took effect on the same date and identifies EC05b3 Matatiele, Map 9, Eastern Cape, with KZ5a3 as its former code. [Constitution Thirteenth Amendment Act](https://www.justice.gov.za/legislation/acts/const13th-2007gg.pdf), [Cross-boundary Repeal Amendment Act](https://www.gov.za/sites/default/files/gcis_document/201409/a24-071.pdf).

A July 2009 statement describes a separate consultation ahead of a future boundary decision. In February 2010, the Court dismissed the challenge to the 2007 Acts after finding that they complied with the Constitution. Current municipal records still place Matatiele in Alfred Nzo, Eastern Cape. [2009 consultation statement](https://www.gov.za/news/media-statements/moutse-and-matatiele-boundary-demarcation-20-jul-2009), [2010 Constitutional Court record](https://collections.concourt.org.za/items/aa43dc2f-38cb-41df-b81e-7548efacd5d4/full), [Matatiele Local Municipality](https://www.matatiele.gov.za/about-us/).

## Existing code and inference

Under `policy-engine/src/polisyos/`, `runtime/quality/institutional_event_intake.py::InstitutionalEventScope` binds named jurisdiction and territory. `InstitutionalEvidenceEvent` preserves issue, receipt, and effective times. Intake verifies issuer appointment, signatures, source cuts, and replay. Its `InstitutionalAct` decision is `adopted` or `duty_transferred`, with no explicit invalidity-and-suspension fact.

`DecisionBasisSelector` in `runtime/quality/decision_basis_reissue.py` keys adopted acts by source, provision, and norm. `_derive_graph` turns changed acts into a `legal_change` advisory and affected or unchanged claim result. `run_lifecycle.py::_MONITOR_TRIGGER_BY_SOURCE_CLASS` maps it to `LAW_CHANGE`. `policy_trajectory.py::_legal_status` consumes exact jurisdiction, territory, population, effective-date, and known-at bindings. `runtime/quality/legal_action_applicability.py::LegalActionPublicationApplicabilityVerifier.replay` keeps local admissibility limited for publication. These are reusable event, reissue, and policy-scope owners.

The inspected path has no artifact binding one address or coordinate to a dated map and then into claim scope. The scoped gap is `artifact_missing` for that relation, `bridge_missing` into claim reissue, `surface_missing` for the address timeline, and `semantic_test_missing` for the exact replay. This does not establish that the generic legal or event producers are absent.

## Proposal

Reuse institutional intake and decision-basis reissue. Add only the missing boundary relation and court-order semantics if an owner audit finds no existing type. Bind a verified location to dated municipal maps and correction notices, the Court order, both 2007 Acts, source-cut history, and any service-specific transition. Preserve effective, issue, receipt, and known-at times. Bind membership to the map edition and affected claim.

A reviewer view should lead with the fixed location, then show provincial, district, and local membership by date. Keep “invalidity declared,” “order suspended,” “corrective Act effective,” and service implementation as separate states. Let reviewers compare maps and open sources with keyboard-accessible links. Public projection should expose the scoped finding and limitation. PolicyOS can replay the evidence relation. Courts and legislatures retain authority over orders and boundaries, and agencies retain service execution.

## Discriminating replay

Hold one verified point in the former Matatiele area fixed. Compare a date before 1 March 2006, one between 1 March 2006 and 14 December 2007, and one after 14 December 2007. The first is KwaZulu-Natal and the later periods are Eastern Cape. During the middle period, show invalidity and suspension together so the result does not silently revert to KZN. After the corrective Acts, bind the result to Map 9. A 2009 consultation record without an effective boundary Act must leave membership unchanged.

The negative control changes only address spelling or adds that consultation record while keeping point and map edition fixed. Jurisdiction must not change. Removing suspension or the December 2007 Act from the selected source cut makes the affected result limited or review-required. Falsify the gap if a current consumer already replays these acts and maps for the same point and passes this control. The experiment is proposed and unrun.

## Pattern pass

P01/P02 cover the bridge, P03 the timeline surface, P04/P05 status composition and authority, P07/P08 rule and time replay, P10/P32/P37/P38 evidence and property-level discrimination, and P27 reuse of canonical owners. The closest overlap is `interactions/remedy-08.md`, which separates court-ordered continuity from later recovery. This case isolates territorial membership and map versioning. The judgments and Acts examined here are English. I did not locate a local-language consultation transcript in the records reviewed.
