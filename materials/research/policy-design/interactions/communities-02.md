# Establishment and enterprise units reverse a safety-priority ranking

**Candidate research.** The decision is how to rank workplace safety outreach when the records describe establishments but an intervention might be assigned to a worksite or an enterprise.

## Public record and operational unit

OSHA’s 2023 Injury Tracking Application (ITA) provides a realistic public case. Its year-end report says that by May 31, 2024, 385,488 establishments submitted Form 300A summaries covering 1,538,299 injuries and illnesses. A subset of 90,461 establishments submitted 883,372 Form 300/301 case details. OSHA describes 300A summaries as establishment-level and case details as incident-level. The user guide says a summary row is one establishment-year, case rows link through OSHA’s assigned `establishment_id`, and hours worked are establishment totals. OSHA notes that records represent submitters, not the full workforce, and it does not validate employer-reported counts. Occupations are machine-coded from descriptions, with uncoded records excluded from the occupation table. This is operational data with stated limits, not a workforce census. ([OSHA, 2023 Work-Related Injury & Illness Summary, pp. 2–5](https://www.osha.gov/sites/default/files/OSHA_2023_Work-Related_Injury_and_Illness_Summary.pdf); [OSHA ITA data page](https://www.osha.gov/itadata); [ITA Data Users Guide, pp. 3–4](https://www.osha.gov/sites/default/files/ITA_data_users_guide.pdf#page=4))

OSHA defines an establishment as a physical business location and allows limited combinations or separations under stated conditions. Form 300 and 300A records belong to that unit. ([29 CFR 1904.46](https://www.osha.gov/laws-regs/regulations/standardnumber/1904/1904.46); [OSHA recordkeeping guidance](https://www.osha.gov/recordkeeping/resources)) A site-specific On-Site Consultation is a plausible action, but the employer must request it. The visit may cover the full workplace or selected hazards, and states prioritize requests from more hazardous operations and smaller businesses. ([29 CFR 1908.5](https://www.osha.gov/laws-regs/regulations/standardnumber/1908/1908.5); [OSHA consultation visit](https://www.osha.gov/consultation/getting-started))

## Same records, opposite rankings

This four-row fixture follows the public ITA field shape and OSHA’s formula `(cases × 200,000) / employee hours`. The numbers are illustrative, not observations from named employers. Only the grouping and weighting change.

| Enterprise | Establishment | Cases | Hours | Rate per 100 FTE |
|---|---|---:|---:|---:|
| A | A1 | 10 | 100,000 | 20.0 |
| A | A2 | 100 | 2,000,000 | 10.0 |
| B | B1 | 20 | 100,000 | 40.0 |
| B | B2 | 20 | 4,000,000 | 1.0 |

The equal-establishment mean describes the typical site in each enterprise. A averages 15.0 and B averages 20.5 cases per 100 FTE, so B ranks higher. Pooling the same records by hours answers the enterprise-wide exposure rate. A is `110 × 200,000 / 2,100,000 = 10.48`; B is `40 × 200,000 / 4,100,000 = 1.95`. A now ranks higher. A site-specific ranking puts B1 first at 40.0. These are different reporting questions. None alone identifies an authorized treatment unit.

Statsmodels 0.15.0 `DescrStatsW` computes a weighted sum and divides by total weights in its `sum` and `mean` properties. Passing site rates with hours as weights reproduces the pooled rate. This confirms a transform, not representativeness or causality. Its weighted tests do not establish design-based inference for submitted OSHA records. ([statsmodels 0.15.0 weighted-statistics source, `DescrStatsW.sum` and `.mean`](https://www.statsmodels.org/stable/_modules/statsmodels/stats/weightstats.html))

## Treatment, missing links and local path

For a site-specific consultation offer, the assignable candidate is the `establishment_id` and worksite. Employer request and accepted scope remain separate lifecycle facts. A corporate safety program would instead be assigned to an employer or parent. Public ITA data establishes an establishment key, not a verified enterprise-parent key. Do not roll up by similar names. Preserve site rates, mark enterprise results unavailable when a parent link is absent or conflicting, and publish the enterprise ranking only after a time-valid, independently reconciled crosswalk.

The closest local consumer is `CompareService.build_compare` in `policy-engine/src/polisyos/runtime/http/services/compare.py:45`. `GET /api/v1/runs/compare` in `policy-engine/src/polisyos/runtime/http/routes/runs.py:9555` reads tenant-scoped runs and returns a `ComparisonFrame`, comparability report and deltas while auditing status and delta count. `QuantityValue` in `policy-engine/src/polisyos/core/contracts/runtime.py:1510` carries point, unit, metric ID, lineage, uncertainty and time. The frame can carry population and broad unit policy, but the service sets population to `None` and warns that population, period, measurement method and desired direction are unestablished. `ComparisonFramePanel` in `policy-engine/apps/runtime-dashboard/src/features/runs/compare/ComparisonFramePanel.tsx:11` displays “population unknown” and those warnings. This is an honest descriptive surface, not an OSHA intake or parent-link bridge. The proposed ITA producer is `producer_missing`; the enterprise crosswalk bridge is `bridge_missing`.

## Decision and falsifier

Prefer establishment-level reporting for site outreach because that is the ITA and OSHA recordkeeping unit. Preserve worker-hour pooled rates separately and condition enterprise claims on a verified parent link. A useful interaction is intervention-by-job-family within establishment, with establishment as assignment and uncertainty cluster. Because OSHA occupation coding is incomplete, retain uncoded cases and limit claims to coded submitters. For an offer beginning after 2023, use the pre-offer 2023 rate as a negative-control outcome. If later assignment predicts that earlier rate, selection or time binding remains unresolved.

The distinguishing probe holds all four rows fixed, computes site rates, equal-site means and pooled enterprise rates, then removes or conflicts one parent link. Only the enterprise output should become unavailable. Relevant patterns are P19 aggregation laundering, P35 complete denominators and P37 predicate provenance. PolicyOS can publish a scoped descriptive candidate and its limitations. It cannot order an OSHA visit or supply the employer’s request. The recommendation is disconfirmed if a complete verified parent crosswalk shows rankings invariant across scopes and the governing program assigns treatment only at enterprise level.
