# The UK two-child limit separates announcement from fertility response

## Decision

Should an official announcement move a PolicyOS behavior forecast before the rule takes effect? Treat response as a candidate until evidence shows affected people knew the rule, had a feasible choice window, and were exposed. Keep institutional intent, household knowledge, and response distinct.

## Timeline

The Summer Budget on 8 July 2015 proposed limiting Child Tax Credit support to two children for third and later births after April 2017. Separately, it announced the same limit for families making a new Universal Credit claim from April 2017. It protected existing tax credit and UC entitlements after interruptions under six months and kept Child Benefit unchanged. The 2016 Act supplied statutory authority for the UC child-element limit. Later operational statistics use a third or later child born on or after 6 April 2017 as the affected child, subject to exceptions and means testing. Keep the initial UC new-claim wording distinct from the later birth-date criterion. ([Summer Budget 2015](https://www.gov.uk/government/publications/summer-budget-2015/summer-budget-2015), [Welfare Reform and Work Act 2016, s. 14](https://www.legislation.gov.uk/ukpga/2016/7/section/14), [DWP April 2026 statistics](https://www.gov.uk/government/statistics/universal-credit-claimants-statistics-on-the-two-child-limit-policy-april-2026/universal-credit-claimants-statistics-on-the-two-child-limit-policy-april-2026))

The announcement and cutoff were 638 days apart. ONS assumes about 38 weeks from conception to birth. A conception after the announcement could still produce a pre-cutoff birth until about 14 July 2016, leaving roughly twelve months for acceleration or spacing under that convention. Pregnancy length and household circumstances vary, so this window alone does not show control of birth dates. ([ONS conception statistics guide](https://www.ons.gov.uk/peoplepopulationandcommunity/birthsdeathsandmarriages/conceptionandfertilityrates/methodologies/userguidetoconceptionstatistics/pdf#page=4))

## Evidence

Use the final 2025 Reader, Portes and Patrick journal article. It joins England and Wales birth-register microdata with Annual Population Survey denominators. Birth records lack benefit receipt, so family occupation proxies for low income. The design crosses that proxy with two or more existing children and compares it with higher-income larger families and low-income families with zero or one child.

A raw post-2017 decline among the treatment group is offset by declines among untouched groups. The preferred triple-difference estimate is small, positive, and statistically significant. Post periods beginning 9, 12, 15, and 18 months after the July 2015 announcement give similar positive estimates and no detectable anticipation effect. The preferred local regression discontinuity estimate at 6 April 2017 is −0.7 percentage points, about 10% of its control mean, and statistically insignificant. The authors regard an outlier just before the cutoff as unlikely to show precise parental control of birth timing. Smaller subgroup changes or individual timing shifts remain possible. Birth counts do not identify whether households spaced pregnancies, changed pregnancy decisions, or learned of the rule. ([Reader, Portes and Patrick, 2025](https://link.springer.com/article/10.1007/s11113-025-09935-5))

## Knowledge and awards

CPAG surveyed 974 affected families recruited through an online benefit calculator in 2019–20. Fifty-one percent recalled awareness when their youngest child was born. The selected sample includes reports of exception difficulty and omits parents deterred from another birth. It cannot estimate awareness among all parents.

DWP’s final pre-removal April 2026 UC release counted 495,990 affected households, 478,120 with at least one child element unpaid under the rule, and 29,460 with an exception. It estimated 436,780 would see an award increase if circumstances stayed unchanged. These records capture award exposure and claimed exceptions. Birth response and unclaimed access barriers remain unmeasured. Chzhen and Bradshaw found larger-family poverty rose from 27% in 2015 to 37% in 2019/20 and real incomes fell. Their design is explicitly non-causal. ([CPAG survey report](https://cpag.org.uk/sites/default/files/2023-08/No%20one%20knows%20what%20the%20future%20can%20hold.pdf#page=17), [DWP April 2026 statistics](https://www.gov.uk/government/statistics/universal-credit-claimants-statistics-on-the-two-child-limit-policy-april-2026/universal-credit-claimants-statistics-on-the-two-child-limit-policy-april-2026), [Chzhen and Bradshaw, 2024](https://onlinelibrary.wiley.com/doi/10.1111/ijsw.12642))

The Universal Credit (Removal of Two Child Limit) Act 2026 received Royal Assent on 18 March 2026. Its GB and Northern Ireland provisions apply to assessment periods starting on or after 6 April 2026. Child Tax Credit closed in April 2025. The Act changes prospective UC award periods, leaving past conception and birth choices in their original exposure period. ([Act, enacted s. 3](https://www.legislation.gov.uk/ukpga/2026/13/section/3/enacted))

## Existing code

In `policy_trajectory.py::_transition`, the producer checks dates, a matching legal act, feasibility, and an unchanged elapsed prefix. `read_policy_trajectory` limits the result to local candidate comparison. `rollout_evaluation.py::_study` calculates target and comparison exposure and flags comparison exposure. `run_design_workspace.py::_project_alternative` projects study status and reasons. Its link from benefit eligibility, child-level exceptions, and actor knowledge to fertility outcomes is `bridge_missing`. The occupation proxy differs from a verified claim, a P38 boundary.

## Replay

Pair low-income families with two or more existing children against an untouched low-income cohort with zero or one child. Retain higher-income families with two or more children and higher-income families with zero or one child as the other cells in the four-cell comparison. Bind announcement, enactment, effective date, conception window, birth date, claim or receipt, exception evidence, and rule version separately.

Include a stale or mixed record where one child has a multiple-birth exception but a later singleton is evaluated under another rule edition. Resolve the exception child by child. Stale or unresolved evidence should make that arm limited and should not silently zero out the household’s exposure. Separate birth probability and spacing from child-element receipt and income.

Carry actor knowledge and feasible choice windows as sourced inputs, then report a candidate estimate or bound. A source-bound finding of changed behavior after announcement among informed eligible families, with stable untouched cohorts, would support upgrading the response estimate. Current aggregate evidence cannot establish that path. No product tests or policy experiments were run. Relevant patterns are P08, P10, P14, P24, P37, and P38.
