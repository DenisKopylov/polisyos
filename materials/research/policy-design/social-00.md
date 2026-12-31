# Human outcomes across programmes: scope, receipt, and evidence

*Candidate synthesis from the five case studies. This is a research proposal, not an audit of every PolicyOS route.*

## What changes when the question is about a person

The five files follow an education, nutrition, health, enterprise, and land-registration programme across design, completion, independent review, and a later assessment. Their main lesson is consistent. A government or project can report a successful output while the intended human outcome remains unresolved. The useful next question changes with the disputed link.

- In Nepal, the breastfeeding estimate changed from 69% to 58%. Different waves included 282, 141, and 80 local units and different household samples. Only 6% of wards selected breastfeeding as a focus. An overall trend, an intervention delivered in a selected ward, and an attributed effect are separate claims. The later review both questions the interpretation of the target and finds the survey design rigorous. Keep both points. [social-01](social-01.md)
- In Laos, the project-district primary-completion series ends at 51% against its 70% target. The ICR also gives a national value of 92.8%. A later provincial series measures different boundaries and years. Changing the population scope alone flips a success verdict. The value for either scope remains useful if both claims retain their own names and denominator. [social-02](social-02.md)
- In Macedonia, the project completion report's displayed counts and percentage descriptions do not all reconcile. The later assessment finds a credible incentive for hospitals to retain reimbursed cases and says primary-care payment share fell. A lower referral count cannot establish a shift to effective primary care. [social-03](social-03.md)
- In Guinea, an originally planned comparison evaluation was not carried out. Sales rose 67% in the selected sample between survey waves, and the reported beneficiary mix was 47.9% women-owned or run. Neither figure identifies a causal lift or the population proportion reached. The later independent assessment downgraded its efficacy judgment. [social-04](social-04.md)
- In Indonesia, “registered,” “signed,” and “given to the landholder” describe different stages. The borrower’s larger closeout totals could not be validated by the Bank. A national parcel estimate also covered a different land frame from the project's selected provinces and exclusions. [social-05](social-05.md)

## Architectural recommendation

Keep these as typed, source-linked claims whose scope cannot silently expand. At minimum, evidence consumers need the measure and unit, numerator and denominator where applicable, intended and observed population, geography, observation period, definition and rule version, source identity and lineage, and whether a statement is descriptive or causal. The recommending authority and public audience belong on the consumer decision. A result may be accurate for its original group and still be inadmissible for another one.

Prefer one policy-universal evidence contract with composable scope facets over a country or ministry catalogue. An actor is a role in a claim and an external act has its own producer and proof. An internal programme report, an independent validation, a later revisit, and linked administrative receipts can carry different relationships even when they mention the same result. Repeated quotations of the completion report do not create new independent measurements. When rules or populations change, preserve the earlier version and ask for the same-scope series, if one exists.

PolicyOS already has substantial reusable parts. `FactualMeasure` and `CausalEstimate` encode different evidentiary forms in `scientist/evidence/claims/source_semantics.py:90–122`. The measure reader checks current rights and signed independent review and projects a source claim to a requested group, measure, applicability, and time. The user-facing decision card only reports a reconciled denominator for selected modeled rows and leaves external population coverage unestablished (`scientist/orchestration/orchestrator/decision_card.py:1396–1430`). That boundary is a useful safeguard. The high-impact fairness gate also refuses a required underpowered check (`scientist/validation/fairness_audit.py:1075–1083`). Existing demand-driven data acquisition and its persisted readback should be considered before any new per-domain retrieval system.

The translator-compliance path provides a counterexample to treating all subgroup output as authority. It binds the audience and candidate identity, marks its purpose diagnostic-only, sets promotion effect to none, and says publication has not occurred (`scientist/policy_design/output.py:544–578`). Its subgroup summary reduces each cohort to one metric delta in `_build_subgroup_report` at `:1441–1474`. That candidate artifact should retain its limited role unless the production result proves a separate, independently reviewed bridge. No product-wide equity gap follows from this one pathway.

## Next work and distinguishing tests

After the baseline stand, test the existing source-claim, demand, causal-readiness, subgroup, and decision-card path with five narrowly changed inputs. First establish which actual invocation reaches each consumer. Then check:

1. Hold a reported value constant and change only target districts to national population. Preserve both records but do not transfer the local success claim.
2. Hold the geography constant and replace a supported same-scope comparator with before/after only. Keep the time trend and set attribution unresolved.
3. Hold a beneficiary count constant and remove identity, uniqueness, or receipt evidence. A delivered-service conclusion must lose support.
4. Feed an evaluation and a review that repeats its data. Preserve the review's assessment while counting its underlying observations only once.
5. Hold a harmed subgroup's observed size small, then remove the supporting rows. Keep the overall estimate while refusing a confident subgroup safety claim.

Read back the stored artifact and the normal UI/API projection. Check a positive case too, such as a fully reconciled recipient ledger or a supported comparison, so that the system does not turn uncertainty into a blanket refusal. Revise only affected claims when a source, indicator, receipt, policy version, or denominator changes.

The acceptance signal is a user-visible claim with a stable denominator, provenance, time and group scope, an honest descriptive/causal status, and a trace to the external evidence. An independent assessment may disagree with the originating institution. Preserve both judgments and their dependencies so that a later update can reopen exactly the claims it affects. The core open-ended task is identifying which evidence changes the next policy action, not mimicking any particular national procedure.

## Pattern pass and limits

The material directly implicates P10 (semantic adequacy), P14 (effective independence), P35 (complete denominator), and P07/P08 (versioned rules and time roles). Existing safeguards also show why P04/P05 status composition and purpose-scoped authority need precise consumer checks. The target is a real producer-to-consumer demonstration with a removal or scope-change control, not another data-shaped contract test. Search-index totals and the present five-case purposive sample do not estimate how often these failures occur across policies. Source-set completeness and general prevalence remain unmeasured.

**Practical consequence:** preserve scope, measurement stages, and causal support separately when PolicyOS describes outcomes for people. **Disconfirming observation:** a live, independently replayed path showing correct denominator, receipt, causal comparison, and subgroup uncertainty at every consumer would justify closing the relevant bridge question.
