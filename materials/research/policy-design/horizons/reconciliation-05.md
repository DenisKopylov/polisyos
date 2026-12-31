# Cross-series release cohorts protect baseline coherence

## Decision

For a baseline combining a parent measure and components, bind a replayable compatibility cohort. Latest-per-series supports a single-series view. A shared as-of cutoff establishes availability, but not common definitions, populations, seasonal-adjustment branches, rebasing, or backfill coverage. Different publication dates may compose after a verified bridge establishes a common basis. An absent or unbridged member requires a declared partial refusal and leaves the aggregate unresolved.

## Official production practice

I read the ONS 2024 reweighting explanation and December 2024 release directly. Because of time constraints, the February 2024 exercise reweighted only the latest 15 months. ONS modelled selected headline status levels by sex and age back to mid-2011. Other LFS series retained a step discontinuity between June–August and July–September 2022, also affecting Workforce Jobs and the public/private split in Public Sector Employment. Annual Population Survey datasets stayed on old weights. [ONS, Impact of reweighting on LFS key indicators, 2024](https://www.ons.gov.uk/employmentandlabourmarket/peopleinwork/employmentandemployeetypes/articles/impactofreweightingonlabourforcesurveykeyindicators/2024)

The December 2024 release reweighted LFS periods from January–March 2019. Earlier headline seasonally adjusted series were modelled back, while other series kept a discontinuity. ONS recommends reading LFS alongside Workforce Jobs, Claimant Count, and PAYE RTI, while unemployment and self-employment remain LFS-only. [ONS, Employment in the UK: December 2024](https://www.ons.gov.uk/employmentandlabourmarket/peopleinwork/employmentandemployeetypes/bulletins/employmentintheuk/december2024)

The January 2026 quality update says pre-2019 headline series were scaled to population changes rather than built from reweighted microdata. Its indicative approach scales component proportions using population information by sex and age. ONS intended to reweight LFS, APS, longitudinal, and household datasets to one population time series during 2026–27. That is a plan, not completed compatibility evidence. ONS guidance also identifies definition and seasonal breaks as issues to address before adjustment. [ONS, Labour Force Survey quality update, January 2026](https://www.ons.gov.uk/employmentandlabourmarket/peopleinwork/employmentandemployeetypes/articles/labourforcesurveyqualityupdate/january2026) · [ONS, Seasonal adjustment](https://www.ons.gov.uk/methodology/methodologytopicsandstatisticalconcepts/seasonaladjustment)

## Local path and boundary

Measure vintages (`../measure-02.md`), release selection (`../interactions/vintage-00.md`), and followup (`../followup.md`) cover which edition supports one historical claim. This note addresses relations among selected series.

`scientist/methods/backtesting/dated_replay.py::run_dated_replay` reads exact forecast, baseline, and outcome artifacts, checks cutoffs, and requires matching metric, population, and unit. It replays one metric. Forecasts carry method/calibration fields; observations carry revision/availability. `data_forge/domains/catalog/knowledge/measurement_binding.py::replay_selected_scoped_measurement_facts` reopens exact selected lineage, while its default path does not establish currentness.

`runtime/quality/temporal_policy_baseline.py::_read_delivery_points` requires one measurement and population. Each journal must match the measurement version and retained/visible dates, then the latest known journal is selected per reference period. The economic `WealthGiniObjective.evaluate` recomputes against the current active population. Its README says old scalar snapshots describe their captured population. These are useful controls, but neither composes external statistical series.

`runtime/quality/epoch_denominator_reconciliation.py` scans the full artifact store and recomputes a relation between Runtime and Scientist denominators, refusing mismatch or ambiguity. It matches dependency identities, not statistical definitions. `runtime/http/services/public_decision_verification.py::PublicDecisionVerificationService.verify` authenticates retained report/document bytes. Its contract leaves current authority and status selection unestablished, so report integrity does not establish source currentness.

No cross-series cohort producer, artifact, or consuming compatibility check appeared in these inspected paths. For this relation, status is `absent/unallocated`. The gap is a cohort-wide compatibility relation and a consumer that uses it for parent/component admission and selective recomputation. No full repository census was done. Pattern pass: P07/P08 (replay/time), P10/P12 (adequacy/producer handshake), P14 (independence claims), P29/P37 (recomputed bridge evidence), P35 (complete denominator).

## Competing paths and distinguishing case

A common cutoff can mix a parent’s new rebase/seasonal branch with a child on an older definition. In a synthetic known-arithmetic case, cohort R0 has parent 100 and components A 60, B 40. At a later cutoff, parent 108 and A 65 use a new basis, while B’s latest value remains 40 from R0. Independent latest yields residual 3. B’s delayed backfill later arrives as 43 on the new basis, closing the cross-date comparison at 108. These are synthetic values, not ONS observations.

A cohort binds the complete member set, exact refs, reference windows, populations, units, definitions, adjustment branches/factors, rebasing, coverage, and bridge. For ONS’s pre-2019 headline series, a scaling bridge must name population inputs, sex/age scope, operation, covered periods, and method version. That path differs from reweighted microdata. Equal vintage IDs or a planned family reweighting do not establish LFS/APS compatibility.

Different publication dates pass when members share a verified basis. If B is absent or unbridged, the consumer returns a partial refusal naming B. When B arrives, recompute the parent and dependent claims. Hold an unchanged PAYE RTI artifact as a negative control for the LFS-only correction. Its ref and outputs depending only on it remain byte-identical. This tests selective recomputation without treating the control as statistically independent.

The distinguishing experiment replays R0, adds parent/A revisions, then delivers B’s backfill. Compare independent latest with cohort admission and downstream replay. Remove bridge bytes while retaining its label and verify refusal. Hold PAYE RTI fixed and verify it is not recomputed. These experiments were not run. Falsifier: if a real mixed-basis case reproduces the publisher’s declared aggregate under independent latest selection, and removing the bridge never changes admission, the cohort gate adds no semantic value for that scope.

PolicyOS can establish whether selected inputs form a replayable comparison and disclose a limitation. The statistical agency owns official series and bridges. Reuse exact source/dependency replay first, then add the smallest cohort relation at the multi-series calculation owner. Defer a generic release service until a consumer needs that boundary.
