# EITC outreach needs a no-offer counterfactual

Candidate research.

## Decision

Should PolicyOS recommend scaling a reminder to potentially EITC-eligible nonfilers? Compare a preregistered offer with no proactive contact for the exact target roster. Report assignment effects on return filing, EITC claimed, IRS determination, and payment separately. The IRS retains eligibility determinations and refund authority under the existing credit rules.

## Evidence and scope

IRS CP09 and CP27 notices say a person may qualify and ask them to return a worksheet. The IRS reviews a returned claim before paying or denying it. Claiming also requires qualification and a federal tax return. A notice leaves individual eligibility unresolved until IRS review. [IRS, CP09 notice instructions](https://www.irs.gov/individuals/understanding-your-cp09-notice) · [IRS, CP27 notice instructions](https://www.irs.gov/individuals/understanding-your-cp27-notice) · [IRS, how to claim EITC](https://www.irs.gov/credits-deductions/individuals/earned-income-tax-credit/how-to-claim-the-earned-income-tax-credit-eitc)

Guyton et al. used W-2/1099 reports and IRS records to identify people with income and no return, then applied screens and matched possible qualifying children. The underlying paper calls them *potentially EITC-eligible*: a later return could reveal additional income, family, or eligibility facts. In the 2014 RCT, 360,352 people remained after address updates. 199,910 were assigned one of six mailings and 160,442 received no intervention. Mailings increased current-year filing by 0.6–1.0 percentage points. The authors report similar EITC-claim rates among filers; the evaluation summary reports higher EITC dollars paid. Keep these measured stages separate. The one-time filing effect did not persist to the next year. This evidence is bounded to the selected outreach frame. [Guyton et al., “Reminders & Recidivism”](https://www.nber.org/system/files/working_papers/w21904/w21904.pdf) · [GSA Office of Evaluation Sciences summary](https://oes.gsa.gov/projects/eitc-filing/)

Keep the California letter study’s estimand distinct. Bhargava and Manoli randomized message content for 35,050 filers who had already ignored an IRS reminder. Every arm got a second mailing. The simple notice and worksheet control had 23% response; the complex second mailing had 14%. Because all arms got a second mailing, these rates compare message content after prior contact. [Bhargava and Manoli, *American Economic Review* (2015)](https://www.cmu.edu/dietrich/sds/docs/bhargava/bhargava-aer-2015.pdf)

The IRS’s Tax Year 2023 participation estimate is 82.2%, linking an ACS-based eligibility model to IRS payment records. The CPS estimate for the same year is 79.7%. IRS says the 2023 ACS method is experimental and not comparable to other ACS years. This population measure supplies context, not an individual cohort’s no-contact outcome. [IRS, EITC participation rates and methodology](https://www.irs.gov/tax-professionals/eitc-central/eitc-participation-rate-by-state)

## Existing PolicyOS path

`StudyRegistration` at `policy-engine/src/polisyos/runtime/quality/study_protocol.py:132` freezes treatment and comparison assignments, rollout, metric, windows, and stopping rules. `StudyExposureUnit` at `study_protocol.py:166` separates `received`, `not_received`, and `unknown`; `StudyOutcomeUnit` at `study_protocol.py:219` separates observed, missing, and excluded results. `execute_study_protocol` at `study_protocol.py:1165` persists the assessment, and `read_study_protocol` at `study_protocol.py:1173` replays it. `policy-engine/src/polisyos/runtime/quality/confirmatory_feedback.py:397::_candidate` consumes that study and requires a matching registered window and institutional outcome.

The integration tests `policy-engine/tests/integration/runtime_quality/test_study_protocol.py:192::test_registered_roster_reports_receipt_bounds_without_promoting_assignment` and `policy-engine/tests/integration/runtime_quality/test_study_protocol.py:423::test_zero_confirmed_treatment_receipt_does_not_emit_an_effect_estimate` preserve the denominator and withhold an effect at zero receipt. `policy-engine/tests/integration/runtime_quality/test_confirmatory_feedback.py:430::test_confirmatory_consumer_requires_exact_window_denominator_and_execution` checks its downstream basis. I inspected these tests without running them.

Two limits matter. This module checks a signed assignment roster against rollout arm counts but does not reconstruct randomization from a frozen roster and random draw. The external IRS record path and generic study consumer exist, but no EITC-specific bridge binds authenticated contact, filing, claim, determination, and payment records into typed outcomes. That case-specific seam is `bridge_missing`. `StudyProtocolRead` limits authority to selected local study evidence and excludes publication, population coverage beyond registered assignments, and a receipt effect without separate identification. Publication is `surface_out_of_scope` at this seam.

## Prospective discriminator

Synthetic probe, not run. Freeze 100,000 records passing a versioned potential-eligibility screen. Assign 50,000 to one reminder and 50,000 to no proactive contact under the same EITC rules. The historical 0.6–1.0 point filing effect implies 300–500 additional filed returns in the treatment arm if it transports. Treat that as a filing planning reference. Keep the ITT denominator, delivery, return, claim, IRS determination, and paid amount separate. If delivery is unknown for 30,000 treatment assignments, retain the 50,000-person ITT and leave the effect of receipt unestablished without a justified instrument.

Pre-mail return and payment history is a negative control and should be balanced by assignment. Falsify transport of the earlier filing effect if a high-powered current-year comparison with source-verified assignments excludes a 0.6 point increase. An incomplete payment join leaves payment outcomes limited. The specific trial was not run.

## Pattern pass

P02 applies to the IRS-to-study bridge. P04/P05 separate status and authority. P07/P08 bind tax-rule versions and time roles. P10/P35 protect stage meaning and denominators. P37 applies to assignment provenance because a signed roster alone does not show how units were assigned. For a new study, assignment independence is `not_established` until a random-draw source is independently reconciled; the result must stay descriptive until then.

Practical consequence: reuse the finite-study path for a current-year no-contact comparison with source-bound assignment and payment evidence. Disconfirming observation: an existing EITC consumer already replays these exact stages and the no-offer contrast from complete records.
