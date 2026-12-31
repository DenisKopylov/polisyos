# Pairwise water-service margins do not identify the safely managed population

## Decision

For a local claim that households satisfy all three criteria, should PolicyOS treat the JMP minimum as exact joint membership or keep the global indicator separate from a target-specific joint bound?

## Confirmed measure and frame

The 2024 metadata defines SDG 6.1.1 as improved water accessible on premises, available when needed, and free from faecal and priority chemical contamination. Source means collection point. “Most of the time” means at least 12 hours a day or four days a week. Priority quality measures include *E. coli*, arsenic, and fluoride. WHO/UNICEF are custodians. Survey targets range from national to subnational. [2024 SDG 6.1.1 metadata, §§2–4](https://unstats.un.org/sdgs/metadata/files/Metadata-06-01-01.pdf)

The 2025 JMP report estimates each criterion separately, scales by improved-source users, then takes the minimum. It separates urban and rural estimates where possible. Country estimates require at least 80% population coverage. A safe-service estimate needs quality and one other criterion. Regional/global criterion data need 30% coverage of the regional improved-source population. The 2023 report says separate source frames often prevent household joins, so the minimum overestimates people meeting all three. [JMP 2025 report, Annex 1](https://data.unicef.org/wp-content/uploads/2025/08/jmp-2025-wash-households-launch.pdf) [JMP 2023 report, Box 3](https://washdata.org/sites/default/files/2023-07/jmp-2023-wash-households-launch-version.pdf#page=46)

JMP’s general methods page says 50% country coverage, while the 2025 report says 80%. 2024 metadata also excludes datasets below 80%. The 2018 JMP/MICS W5 availability and W6 source-quality tests use a 4–5 household-per-cluster subsample, so records may differ. Pin method edition and survey frame. [JMP estimation methods](https://washdata.org/topics/methods/estimation-methods) [JMP 2018 core questions, W5–W6](https://washdata.org/sites/default/files/documents/reports/2019-03/JMP-2018-core-questions-for-household-surveys.pdf)

## Exact counterexample

Take 100 households, all using improved sources in one fixed population and period. Let A mean on premises, V available when needed, and Q quality passes. In both worlds, A×V is 11:40, 10:30, 01:20, 00:10. A×Q is 11:30, 10:40, 01:20, 00:10. V×Q is 11:25, 10:35, 01:25, 00:15.

| World | Nonzero (A,V,Q) household cells | A∩V∩Q |
|---|---|---:|
| I | 000:10, 100:5, 110:35, 101:25, 011:20, 111:5 | 5% |
| II | 111:15, 110:25, 101:15, 011:10, 100:15, 010:10, 001:10 | 15% |

Both have A=70%, V=60%, Q=50%, and identical full pairwise tables. The JMP minimum is 50% in both. The joint share is sharply bounded at 5–15%, and the coherent tables attain both endpoints. A hypothetical 10% local threshold flips while all pairwise reconciliations stay fixed. This is synthetic arithmetic, not a country estimate.

## Local runtime and solver precedent

`scientist/validation/fairness_audit.py::GroupMetricBreakdownEstimator._build` and `_build_attribute_frames` form intersections row by row in one `protected` DataFrame, tracking missing groups and combination/row budgets. `_coerce_audit_input` checks lengths but carries no stable sample key or frame binding. `FairnessIntersectionRequirement` selects attributes and a source ref. It does not prove measurements describe the same household.

`scientist/validation/phase5_preflight.py::_fairness_component` reconciles the persisted report’s group inventory, metrics, and reference-pair tests. `_assess_fairness_requirements` says source rows are unavailable for independent membership recomputation. `test_missing_required_population_attribute_blocks_complete_intersection_claim` and `test_phase5_does_not_accept_self_reported_evaluated_intersection` distinguish selected requirements from membership evidence. This path assumes one frame. No product tests were run.

SciPy v1.18.0 `scipy.optimize._linprog.py::linprog` minimizes a linear objective under equality/inequality constraints and variable bounds. Its `test_bounded_below_only_2` example asserts an exact solution under equality and lower-bound constraints. An eight-cell model can minimize and maximize `x_111` under nonnegative cell masses, total mass, and shared-frame margin equations. This solver checks only the supplied equations. It cannot establish common households, matching time, source definitions, or survey representativeness. [SciPy v1.18.0 `linprog` source](https://github.com/scipy/scipy/blob/v1.18.0/scipy/optimize/_linprog.py#L1904-L1931) [matching constraint test](https://github.com/scipy/scipy/blob/v1.18.0/scipy/optimize/tests/test_linprog.py#L3303-L3316)

## Recommendation and boundary

Use the JMP value to reproduce its official indicator. A local point claim needs a content-bound common frame, household key, period, source type, weights, and quality-test provenance. Shared one- and two-way tables support an interval. Preserve unresolved status if it crosses an action threshold. For example, 2024 national access/availability plus stale 2019 urban-only quality data without household keys has no common denominator. Keep criterion evidence and mark the joint claim `not_established`. Do not bound across incompatible margins.

WHO/UNICEF JMP owns the global indicator. National statistical and water authorities own source records and local authority. PolicyOS may consume records and calculate a candidate bound, but cannot certify water quality. The water-specific cross-source capability is `absent/unallocated` in the inspected path.

For a linked table, permuting rows or consistently renaming IDs must leave its triple result fixed. Removing a verified third-way link while preserving margins must widen a point to the interval. Falsify this boundary if a current JMP country record supplies verified joint evidence or a receiving gate recomputes source-bound three-way membership.

## Pattern pass

P10 covers semantic adequacy. P14 covers evidence dependence. P07/P08 cover method and time versioning. P32/P37 cover resolved evidence and gate predicates. Do not treat `min(A,V,Q)` as proof of `A∩V∩Q`, or unlike frames as shared rows. Preserve estimate, joint table/bound, frame, time, rule version, evidence refs, and authority purpose. Water cross-source capability remains `absent/unallocated`. Acceptance is fixed pairwise tables yielding `[5%,15%]`, verified linkage narrowing it, and row/ID controls leaving it unchanged. No product or solver experiment was run.
