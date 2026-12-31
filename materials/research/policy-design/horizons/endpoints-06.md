# Preserve each principal’s margin before finding a common order

*Candidate research. This note proposes a comparison mechanism and grants no authority.*

## Decision

Decision: whether to collapse institutional significance margins into one score. Preserve each principal’s scoped verdict. Derive a shared partial order only from aligned alternatives, evidence, endpoint, denominator, horizon, and units, while binding each principal’s rule version and authority window separately. Permit one final selection only under a current mandate naming the body and its aggregation or veto authority. These legal thresholds are distinct from social weights.

## Applied decision and alignment limit

Primary sources read were Michigan’s final rule and EGLE MCL page, EPA’s 2024 final-rule summary and primacy FAQ, MDHHS’s regulatory-versus-health-based comparison, and EPA’s 2026 proposed extension page. Michigan’s rule sets PFOA at 8 ng/L for community and nontransient noncommunity supplies. For repeated sampling it uses a running annual average at each sampling point. The Michigan MCL has applied since August 2020. [Michigan Administrative Code R 325.10604g, §§(1)–(2)](https://www.legislature.mi.gov/Publications/JCAR/JCAR%20Files/Rule%20Documents%20by%20Department%20and%20Rule%20Number/Department%20of%20Environment%2C%20Great%20Lakes%2C%20and%20Energy/2019-035%20EG/2019-035%20EG%20FinalRule.pdf#page=38) · [Michigan EGLE public-supply MCLs](https://www.michigan.gov/pfasresponse/investigations/criteria/drinking-water/public-water-supply)

EPA’s 2024 final National Primary Drinking Water Regulation set PFOA at 4 ng/L, also measured as a running annual average at the sampling point. The federal rule required initial monitoring by 2027 and compliance by 2029. EPA says state requirements remain in force until the federal requirements are enforceable, and states implementing the federal program must use standards no less strict than the national regulation. [EPA final PFAS rule summary](https://www.epa.gov/sdwa/and-polyfluoroalkyl-substances-pfas) · [EPA FAQ for drinking-water primacy agencies, April 2024](https://www.epa.gov/system/files/documents/2024-04/pfas_npwdr_faqsstates_4.8.24.pdf)

The 4-versus-8 values are real regulatory thresholds, though their rulemaking records differ in date and evidence. They do not prove the regulators used identical evidence or debated one shared sample. EPA also considered laboratory and treatment feasibility and cost. Michigan’s MCL governs public systems. MDHHS’s 8 ng/L value for private wells is non-enforceable guidance with a different scope. [MDHHS comparison values](https://www.michigan.gov/mdhhs/safety-injury-prev/environmental-health/pfas/learn/mdhhs-comparison-values)

## PolicyOS path

In `policy-engine/src/polisyos/foundry/welfare/social_weight_provenance.py::SocialWeightProvenance`, one `social_weight_ref` binds to one mandate and validity window. Choosing actors and dissent can be plural. `assert_social_weight_provenance_usable_for_value_choice` checks time scope. `frontier_emitter.py::emit_welfare_frontier` takes one provenance and one selected alternative, then emits one frontier and one choice. `build_welfare_frontier_surface` rechecks currentness and downgrades an expired selection.

The runtime consumer is `runtime/quality/design_axes/value_comparison.py::read_value_comparison`, exposed as `scientist compare-policy-values`. It reopens exact decisions, criteria, worlds, and scenarios, computes interval dominance, and `_read_preference` requires one signed provenance ref. An adjacent S8 `ValueChoiceProvenanceRecord` stores multiple provenance and mandate refs with conflict rows. Its builder labels conflicts `contested_multi_principal` and projects them to expert or machine audiences. I found no reader that recomputes a multi-principal comparison on aligned inputs. The repo-quality test requires affected-group, dissent, rights, and schedule-sensitivity disclosures, but does not test a threshold-only conflict on identical measurements. This comparison bridge is `bridge_missing`; its threshold-only semantic probe is `semantic_test_missing`.

## Options and discriminator

Separate verdicts preserve each rule’s principal, jurisdiction, dates, evidence window, and result. They keep both outputs legible, but do not show whether an option survives all active rules.

A robust partial order can answer that question while retaining each verdict. On one aligned outcome bundle, report dominance only when it holds under every admitted principal’s criterion. Otherwise expose the possible preferred set and each principal’s reversal. A common rank requires a signed mandate for that aggregation. Averaging 4 and 8 invents a 6 ng/L rule. A strictest-limit veto requires an effective hierarchy binding that principal for this decision date.

For a threshold-only replay, use one public-water sampling point with four accepted, quantifiable quarterly PFOA results of 5 ng/L. Both rules reduce the same samples to an annual average of 5. Under Michigan’s 8 ng/L criterion, the record meets the threshold. Under EPA’s 4 ng/L criterion, it exceeds the threshold. This demonstrates a practical result change while holding endpoint, denominator, unit, sampling point, and annual horizon fixed. The result is a scoped threshold assessment. It does not by itself establish a current violation or the health effect of treatment.

Timing and supply remain separate. As of December 30, 2026, EPA proposed allowing eligible systems until 2031 to comply, while keeping the PFOA limit at 4 ng/L. EPA cites monitoring, treatment or source changes, financing, and workforce lead time as supply constraints. The extension remains proposed. Resolve a system’s exemption and the operative deadline before reporting enforcement status. [EPA proposed PFOA and PFOS compliance extension](https://www.epa.gov/sdwa/proposed-pfoa-and-pfos-compliance-extension-rule)

The negative control uses four results of 3.5 ng/L. Both criteria then meet their thresholds, so the shared evidence should show no threshold disagreement even though the authorities remain distinct. If one quarterly result is missing, do not treat it as a nondetection. Reapply each rule’s sample-count and reporting-limit provisions and keep a joint conclusion limited until the required input and rule timing are established. The source rules and local code were read directly. The replay is a proposed synthetic test, not an experiment run on a water system.

## Pattern pass

P20 and P22 govern value choice and mandate provenance. P04 and P05 govern mixed status and authority. P10 and P37 require semantic comparison of decisive evidence and timing; P14 guards against counting institutions as independent evidence. Reuse `ValueComparisonBasis` and its reader, then add typed scoped rule applications and an alignment check before robust ordering. Falsify this recommendation if a current reader already recomputes several principal scopes over identical evidence and emits the robust order. No product tests or external-system experiments were run.
