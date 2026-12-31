# Complaint evidence and cohort review

## Challenge

Appeals and complaints are observations of selected events. They cannot, on their own, estimate the error rate across all original decisions. People must notice a problem, know a remedy exists, be able to access it in time, and decide to pursue it. Counts also move when agencies change complaint recording or where people can raise concerns. The Australian Commonwealth Ombudsman explicitly warns that raw complaint counts cannot by themselves measure agency performance. Better recording can increase counts; moving resolution upstream can reduce them. [Ombudsman on complaint data and own-motion review](https://www.ombudsman.gov.au/publications-and-news-pages/publication-pages/speeches/commonwealth-ombudsman/10-april-2014-managing-complaints-effectively-during-difficult-times)

## Primary examples

An Australian Ombudsman investigation of the Job Network examined complaint handling across nine sites randomly selected from 30 sites already identified for high complaint counts, and examined 125 complaint records. This design could diagnose how complaints at those sites were received and handled. Because sites were selected by high complaint volume and records came from the complaints channel, the exercise cannot supply a population-wide rate of defective service decisions. The report also found inconsistent complaint outcomes and missing follow-up. Those records can therefore misstate what action occurred after a complaint, even when an agency marked a resolution. [Own-motion Job Network investigation, pp. 57–58](https://www.ombudsman.gov.au/__data/assets/pdf_file/0031/286690/OMI-report-complaints-handling-in-job-network-investigation-report.pdf#page=61)

A separate Australian investigation followed complaints that visa decision notices were confusing or deficient. The Ombudsman examined a sample of 1,800 notices, found inconsistent quality, and recommended system-wide changes to templates, quality assurance, reasons, and review-right information. The trigger was individual complaints; evidence for a broader process finding came from a sample of the underlying notices. [Visa notification investigation](https://www.ombudsman.gov.au/publications-and-news-pages/news-pages/media-releases/commonwealth-ombudsman/19-dec-2007-ombudsman-investigates-diacs-notification-of-decisions-and-review-rights-for-unsuccessful-visa-applications)

The Ombudsman describes own-motion investigation as a way to examine the scale and causes of recurring problems and possible administrative or policy remedies. Several complaints may trigger that inquiry, but the authority and evidence for a cohort-level conclusion come from the inquiry’s declared scope and investigation, not from complaint totals alone. [Ombudsman process and powers](https://www.ombudsman.gov.au/publications-and-news-pages/publication-pages/speeches/commonwealth-ombudsman/10-april-2014-managing-complaints-effectively-during-difficult-times)

## Design for PolicyOS

Keep three quantities separate:

1. **Observed appeals** are case-level signals, bound to the decision occurrence and the competent issuer’s disposition.
2. **Cohort defect prevalence** needs an explicit population, period, decision-rule version, sampling frame, and an authorized review or an independently checked sample of original decisions. Complaint-channel results may guide where to sample, but cannot silently stand in for the denominator.
3. **Remedy completion** needs evidence that an action was delivered to the affected party. A reversed decision or an agency’s promise to fix a pattern does not establish delivery.

Reuse the existing individual appeal intake and claim-specific review-required and successor-basis path. For a broader review, add a typed institutional cohort-review artifact that binds authority, scope, full population or declared sample, method, findings, and resulting affected claims. Reuse the windowed cohort membership reader for the set and time semantics. The artifact should trigger reevaluation only for matching claims, preserve the prior signed version, and leave decisions, compensation, and implementation with the competent institution. This closes the present bridge gap between case-level appeal intake and review of a declared set. See policy-engine/src/polisyos/runtime/quality/institutional_event_intake.py (appeal intake), policy-engine/src/polisyos/runtime/quality/decision_basis_reissue.py (successor review), and policy-engine/src/polisyos/scientist/methods/backtesting/windowed_measurement.py (cohort membership).

## Discriminating acceptance test

Hold a complaints register fixed. First submit one verified appeal and confirm that only its bound decision is affected. Next add an issuer-authorized cohort-review record covering the same rule version and period, including a decision with no complaint; confirm that only the in-scope claim is marked for reassessment and that no population prevalence is asserted without a verified denominator. Remove the sample frame or change the rule version and require the cohort conclusion to become limited. Finally remove a delivery receipt. This should change the “remedy delivered” count while leaving review findings and appeal dispositions intact. Re-delivery of the same complaint must not add another person or case.

**Limit.** These Australian examples support the separation of complaint observations, cohort investigation, and delivery evidence. They do not establish that every PolicyOS domain needs a new review service. First wire the artifact through existing intake, membership, reissue, and audit surfaces; build a new producer only if a real, authorized cohort-review source is missing.
