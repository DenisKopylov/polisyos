# HUD QCT designation is an annual, capped peer ranking

Candidate research. No product test or PolicyOS replay was run.

## Decision

Should PolicyOS treat Qualified Census Tract (QCT) status as a fixed external input or model how an intervention may change a future HUD designation? Keep the published HUD list as evidence for its effective period. Add a forecast-only replay when an intervention can plausibly move a later income or poverty input. A tract with unchanged conditions can lose future status when peers move ahead under the cap.

## Confirmed HUD rule

26 U.S.C. §42(d)(5)(B) requires a HUD designation and either at least half of tract households below 60% of area median gross income (AMGI), or poverty of at least 25%. Building basis in a QCT may rise to 130%, but status alone does not award a project; state and local agencies allocate credit ceilings. [26 U.S.C. §42](https://uscode.house.gov/us/usc/119-118/t26/s42/) · [HUD 2025 notice](https://www.huduser.gov/portal/Datasets/qct/QCTDDA2025_Notice.pdf)

HUD’s September 9, 2024 notice says QCTs are designated annually as new income and poverty data arrive. For 2025 it used 2020 Census population/household counts, three ACS five-year windows (2016–2020, 2017–2021, 2018–2022), and FY2024 very-low-income limits. HMFA income limits tested eligibility; the full 2018 OMB MSA defined the cap geography. Either criterion had to pass in two windows, subject to reliability checks.

Above the 20% cap, HUD puts tracts passing both criteria in two windows ahead of those passing one. It averages reliable tract average-household-size-adjusted AMGI-limit-to-median-income ratios and poverty rates across the ACS releases, ranks tracts separately by those averages, then averages the two ordinal ranks. More populous tracts win ties. HUD walks the first group, then the second, skipping a tract that does not fit and considering later smaller tracts. [HUD’s 2025 method, §VI.B](https://www.huduser.gov/portal/Datasets/qct/QCTDDA2025_Notice.pdf)

The 2025 metro list uses 2020 tract boundaries and took effect January 1, 2025. [HUD’s 2025 metro QCT list](https://www.huduser.gov/portal/Datasets/qct/QCT2025M.PDF)

## Exact rank-shift example

In an MSA with population 100, the cap is 20. A=8, F=6, B=8, C=4 are eligible dual-criterion tracts with fixed 2020 populations. Their initial (income rank, poverty rank) pairs are A=(1,1), F=(2,2), B=(3,3), C=(4,4). HUD selects A+F=14, skips B because total would reach 22, then adds C for 18.

Next year F’s own ACS values, eligibility group, population, boundary and MSA stay fixed. B’s income and poverty worsen enough to move ahead of F on both measures. The order becomes A, B, F, C. A+B=16; F would make 22 and is skipped; C fits at 20. F loses future designation through peer rank and cap interaction. A tract in a separate MSA with an unchanged complete candidate set is the stable control and should remain designated.

The issued list is the comparator for its year; a reconstructed next list is only a candidate. Missing or stale ACS windows, reliability flags, HMFA limits, full eligible-tract denominator, tract vintage or MSA crosswalk leave future rank `not_established`. A complete application filed before a replacement list can retain prior treatment for up to 730 days, so an existing project claim may stay unchanged after a tract leaves a later list. [HUD 2025 notice, §VII](https://www.huduser.gov/portal/Datasets/qct/QCTDDA2025_Notice.pdf)

## Effects and spillovers

A QCT tract is not an effect map. Baum-Snow and Marion use a credit-size discontinuity, not annual QCT rank. Tracts receiving 30% higher credits got about six more LIHTC units over a base of seven. Nearby rental construction was crowded out in gentrifying areas, but not stable or declining ones. [Baum-Snow and Marion 2009](https://pubmed.ncbi.nlm.nih.gov/24235779/)

Freedman and Owens use historical QCT-rule changes as quasi-experimental variation in development location. Their abstract reports county-level violent-crime reductions, no detectable property-crime effect, and tract evidence suggesting effects were not entirely displaced to surrounding areas. Neither study estimates how policy changes the next HUD rank. [Freedman and Owens 2011](https://www.sciencedirect.com/science/article/abs/pii/S0094119011000301)

## Nearest PolicyOS path

`policy-engine/src/polisyos/runtime/quality/policy_target_reachability.py::execute_policy_target` (line 857) freezes a program family and persists trials; `read_policy_target` (line 1058) reopens witnesses and recomputes coverage and limits. Its `test_native_target_bound_and_false_closure` (line 432) exercises the CLI/API round trip, denominator and false-closure case. It lacks tract population, HUD ranking and list binding. `GeoRegistry.reconcile_transition` in `policy-engine/src/polisyos/ir/registry/registry_fragments.py` (line 321) handles dated geography and denominator-weighted arithmetic but accepts target shares and returns candidate evidence. Prior overlap: `inverse-00.md` covers moving thresholds; `reconciliation-02.md` covers boundary crosswalk assumptions; `../interactions/refute-05.md` distinguishes exposure mapping from spillover claims.

Use snapshot status for current claims. For a future scenario, reuse forward target checks and add complete, versioned rank inputs only if an intervention can move them. Keep the published HUD list `institutionally_supplied`; a simulated next-year list is a candidate. Treasury/IRS interpret and enforce §42; state agencies allocate credits.

Pattern pass: P04/P05 separate candidate and official status; P07/P08 bind rule, data, boundary and application time; P10/P37 require semantic reconstruction from resolved inputs; P14 limits causal claims; P35 requires the full MSA or nonmetro-state denominator; P13 keeps the feature decision-scoped. On this route, HUD-rank producer, persisted inputs, bridge, consumer surface and removal-sensitive semantic test are not established (`producer_missing`, `artifact_missing`, `bridge_missing`, `consumer_missing`, `surface_missing`, `semantic_test_missing`).

Replay the example with the separate-MSA control. Remove B’s new rank evidence or substitute stale ACS data; the forecast must become unresolved while the issued 2025 result stays readable. Falsify this mechanism if a complete, version-matched reconstruction and HUD’s next list keep F designated, or if the project is protected by the prior-list application rule. Practical consequence: show year-specific HUD status apart from candidate future rank; neither promises an award.
