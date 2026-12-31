# Waste fees need a full-flow outcome

## Decision

Should a municipality raise a household PAYT fee, improve separation and collection, change procurement, or keep current practice? Total generation is the objective. Collected organics are a service and diversion measure.

## Records read

Korea Environment Corporation describes apartment RFID weighing, vehicle weighing for restaurant containers, and portable count or volume readers for detached homes and small restaurants. RFID records source, weight, time and fees. It measures disposal through that system. [K-eco RFID system](https://www.keco.or.kr/web/lay1/S1T184C1061/contents.do)

A Korean household survey based on the Korea Rural Economic Institute’s 2017 consumer survey reports public shared boxes for 29.44 percent of households, exclusive containers for 28.78 percent, bags for 25.02 percent and RFID for 11.14 percent. Shared-box users jointly pay management expenses. Cross-sectional responses report less discharge for bag and shared-box users than RFID users. The result is not causal. [Household food-waste survey](https://www.mdpi.com/2071-1050/12/20/8484)

A 2024 Korean panel-study abstract covers 229 local governments in 2015–2021. A one-point increase in RFID PAYT share is associated with 0.44 percent lower food waste per capita and 0.45 percent lower per household. Fee level is not statistically significant. I read only the abstract. It omits full stream coverage and dumping. [RFID PAYT panel study](https://www.dbpia.co.kr/journal/articleDetail?nodeId=NODE12073871)

The Korean government’s 2023 SDG report says recorded food waste rose 1.4 percent per year on average from 2011–2020 despite nationwide PAYT in 2015. It reports 15,999 tonnes per day in 2019 and 15,464 in 2020. The 2020 series is 91.2 percent separately discharged and 8.8 percent mixed into PAYT bags. The report notes classification changes and pandemic-era behavior. It is not causal and does not count dumping. [Republic of Korea SDG report, pp. 84–85](https://mods.go.kr/boardDownload.es?bid=12317&list_no=424603&seq=2#page=84)

Contarina’s 2022 report describes door-to-door organics, residual dry waste, paper, packaging and green waste. Household tariffs are 60 percent fixed by household size and 40 percent variable by residual-dry and green-bin emptyings. It is not a per-kilogram organic-waste fee. Priula’s basin council sets tariffs and directs the operator. [Contarina Sustainability Report, pp. 31–32](https://contarina.it/files/filemanager/source/documenti/Bilancio_2022_DEF_low.pdf#page=31)

The Treviso study abstract covers 95 municipalities in 1999–2008. It estimates a 17 percent increase in the sorted-to-total ratio with PAYT and 15.7 percent with door-to-door collection, with learning and spatial effects. I read the abstract and supplement listing, not data. An Emilia-Romagna abstract reports 10 percent more separate collection and 60 kg less municipal waste per capita annually under staggered synthetic control in 2010–2022. I read that abstract only. Neither establishes leakage or direct transfer to Contarina. [Treviso panel study](https://onlinelibrary.wiley.com/doi/10.1111/sjoe.12122) · [Emilia-Romagna evaluation](https://unifind.unior.it/resource/item/112281)

ISPRA’s Treviso province table for 2023 records 324,125 tonnes separately collected from 363,709 tonnes total, or 89.12 percent and 414 kg per resident. These are managed-stream totals, not material discarded outside recorded channels. [ISPRA Catasto 2023](https://www.catasto-rifiuti.isprambiente.it/index.php?aa=2023&pg=provincia&regid=Veneto&width=)

## Existing PolicyOS path

`normalize_source_observation_rows()` in `policy-engine/src/polisyos/fabric/data_plane/schema_rows.py` emits `ObservationRecord` rows from `policy-engine/src/polisyos/ir/observation/contracts.py`, with metric, value, unit, period, coverage and provenance. `FactualMeasure` and `read_scoped_source_claim()` in `policy-engine/src/polisyos/scientist/evidence/claims/source_semantics.py` bind a source span, independent review, population, time and measure. Its numerator cannot exceed its denominator, so it is a count/rate contract, not a mass balance.

`compare_current_policy()` and `_outcome()` in `policy-engine/src/polisyos/scientist/policy_design/current_policy.py` produce `PolicyOutcome`. `PolicyMeasurement` in `current_policy_inputs.py` fixes the unit to `case`; outcomes count eligibility and registered, admitted and completed cases. `read_current_policy_comparison()` recomputes it. `PolicyRevisionService._native()` in `policy-engine/src/polisyos/runtime/http/services/control/policy_revision.py` consumes it. This process comparison has no waste outcome or bridge from organic, residual, composted and off-channel flows to bounded total generation.

Reuse the generic observation and source-claim paths. Bind streams to one population, geography, mass basis, boundary and period. Carry a leakage and missing-household interval. Operator records need independent reconciliation. Reports from one weighbridge are one evidence lineage.

The pattern pass is P18 for proxy adequacy, P19 for aggregation scope, P14 for evidence independence, P08 for time roles, P10 for semantic adequacy, P04 and P05 for status and authority, and P37 for gate premises. Avoid promoting “less collected” to “less generated.” The generic producer exists, while waste-specific `bridge_missing`, leakage `verification_missing`, outcome-bound `surface_missing` and `semantic_test_missing` remain open.

## Numeric oracle and falsifier

Constructed example, not empirical data. Baseline generation is 100 kg, with 65 kg separate organics and 35 kg residual. A fee candidate records 50 kg organics and 25 kg residual, with 0–30 kg possibly off-channel, for 75–105 kg total. A service and separation candidate records 80 kg organics and 20 kg residual, reconciled to 100 kg. Collected organics makes the fee look 30 kg worse if diversion is the objective. Total generation spans a 25 kg reduction to a 5 kg increase. Keep the fee alive as a limited candidate, but do not rank or promote it until leakage is narrowed.

Compare natural rollout phases on matched cohorts, periods and denominators, binding fee and shared-bin incidence, routes, stream weights, composting, disposal and dumping reports, and procurement. A negative control shifts 10 kg from residual to organics solely through more pickups while total material stays fixed. The generation conclusion must not improve. Removing independent leakage evidence must widen the interval. The recommendation is falsified if independent flow audits put the fee candidate’s entire generation interval below service and no-change arms, with no increase in off-channel disposal. No experiment or product test was run.

Municipal councils or basin authorities make fee, collection and procurement decisions. Operators own service records. Statistical agencies own published definitions. PolicyOS can custody and project signed inputs with their limits. It cannot set fees, enforce disposal rules or certify generation from collected weight alone.
