# A consultation duty is a scoped precondition, not an outcome score

*Candidate research. This note concerns consultation under a duty to consult. It does not infer a concurrence requirement from that duty.*

## Observed legal record

In May 2013, the NEB suspended review because of socioeconomic-impact and Inuit-consultation deficiencies, resuming it after an August filing. The update records an early process response, not a finding of legal adequacy. [NEB process update, 13 September 2013](https://www.cer-rec.gc.ca/en/about/north-offshore/archive/tgs-nopec/process-update-tgs-nopec-geophysical-company-asa-tgs-petroleum-geo-services-pgs-multi-klient-invest-as-mki-northeastern-canada-2d-seismic-survey-project.html)

In `Clyde River`, the Supreme Court required deep consultation because treaty harvesting rights were important and seismic harms could be serious. It found the 3,926-page answer, mostly untranslated, and the available inquiry, participation and accommodation inadequate, so it quashed authorization. If consultation remains unfulfilled, approval must be withheld. A rights-breaching authorization cannot serve the public interest. [`Clyde River`, 2017 SCC 40, paras. 20–24, 39–43, 51–58](https://scc-csc.lexum.com/scc-csc/scc-csc/en/item/16743/index.do)

The same judgment says the duty governs how government acts and does not predetermine the outcome. In the companion `Chippewas of the Thames` case, despite opposition, the Court found meaningful consultation and accommodation sufficient and dismissed the appeal. It expressly rejected a veto over final decisions. [`Chippewas of the Thames`, 2017 SCC 41, paras. 47, 53–59](https://decisions.scc-csc.ca/scc-csc/scc-csc/en/16744/1/document.do)

## Observed PolicyOS path

The closest owner is `policy-engine/src/polisyos/runtime/quality/legal_action_applicability.py`. `LegalActionTarget` (line 111) binds a policy step, edition and scope. `LegalActionRule` (171) selects a provision, version and competence window with one external owner and act or notice conditions. `_ActTerms` (200) allows, denies or revokes. `_qualified_acts` (945) checks appointment, signature, scope and time. `_check_action` (1091) returns admissible, conditional, inapplicable or contested. `execute_legal_action_applicability` (1766) persists and `read_legal_action_applicability` (1776) recomputes the assessment. Its result is limited to local scoped applicability and excludes external legal determination and publication.

`policy-engine/src/polisyos/runtime/quality/policy_package.py::_legal` (line 877) consumes only a matching replay by action, requirement, policy, scope and time. `_status` (1150) composes admissible, limited, contested or blocked. The separate `ParticipationProvenanceRequirementSpec` (line 161) and producer pipeline `_participation_requirement_report` (2182) check claim-bound provenance, representativeness, dissent and allowed use. They show what participation evidence can support, not whether a legal consultation duty was triggered or satisfied.

## Inference and proposal

The bounded gap is narrower than legal-act ingestion. The action rule and act do not bind consultation adequacy to the same target. A signed `allow` could therefore coexist with a process defect invisible to the package consumer. This is a P38 counterexample shape, not a claim that the runtime has passed Clyde River data. Where a legal source requires consultation, the input needs the exact right, group, action and rule version, process evidence, competent external finding, review status and times. Missing or stale evidence should keep the result conditional or contested. A bare objection must not create a veto.

Reuse the legal-action and package owners. If needed, add a source-bound consultation finding keyed to the exact right, affected group, action, legal version, evidence, competent issuer, review status and time. PolicyOS can verify provenance and replay while the institution or competent reviewer determines adequacy. Keep unresolved requirements conditional or contested. Once adequate process is established, disagreement remains visible while the decision returns to outcome comparison.

Pymoo documents penalties and constraint-violation-as-objective, where a process deficit could trade against benefits. Its feasibility-first option still needs a grounded rule. OR-Tools’ assignment example adds capacity and combination constraints before minimizing cost. Reuse that hard-constraint pattern only after a competent source supplies the legal predicate. Neither optimizer can decide consultation adequacy. [pymoo constraint handling](https://pymoo.org/constraints/index.html), [OR-Tools assignment constraints example](https://github.com/google/or-tools/blob/stable/examples/python/assignment_with_constraints_sat.py)

Show process status before benefit ranks, with the right, action, source, authority, version, time and unresolved grounds. Let reviewers inspect evidence and attach a verified external finding for replay. Do not offer a model-authored adequacy toggle or consultation-management workflow. Use keyboard and screen-reader text states without motion-dependent transitions.

## Distinguishing test and pattern pass

On the same target, signed `allow` and benefit matrix, test missing or stale, adequate, and authoritatively unmet consultation findings. Expect conditional or contested, eligible comparison with dissent visible, and a blocked action. Benefit values must not change these states. If the current reader already makes these distinctions under removal and version-mismatch controls, no change is needed.

Patterns P04/P05/P10/P20/P22/P37/P38 apply. The bounded label is `bridge_missing` from rights-specific process evidence to legal-action/package status. Adequacy stays `institutionally_supplied` until a competent source resolves it. A semantic test must show that benefits cannot offset missing evidence and that opposition after adequate consultation does not become a veto. PolicyOS preserves the precondition and reason while institutions retain consultation and legal judgment.
