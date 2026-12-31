# HUD PIT and McKinney–Vento need a scoped bridge

*Candidate research. No product tests or person-level linkage were run.*

## Decision

Can HUD’s point-in-time (PIT) count and the school-year McKinney–Vento count support an outcome comparison or measurement-budget choice without paired rows? Margins can justify a measurement pilot to resolve a material decision-sensitive gap. They cannot identify overlap, an outcome effect, or children “missed” by HUD.

This differs from [the enrollment-dispute case](../interactions/continuity-07.md), which follows one student’s access and institutional actions, and [followup.md](../followup.md), § “Кого мы продолжаем наблюдать,” which asks whether a cohort changed across measures. This asks how to bridge the two counts.

## Confirmed observations

HUD’s 2024 notice defines PIT as an unduplicated count or statistically reliable estimate of sheltered and unsheltered people on one night in the last ten days of January, per Continuum of Care (CoC). PIT uses HUD’s definition; HUD flags unsheltered enumeration and geographic coverage limits. The 2024 AHAR reports 148,238 people under 18: 137,159 sheltered and 11,079 unsheltered. [HUD’s 2024 PIT notice, §§4.1–4.2](https://www.hud.gov/sites/dfiles/CPD/documents/2024-HIC-and-PIT-Data-Collection-Notice-2023-11-02.pdf#page=25) · [2024 AHAR, Exhibit B1-1](https://www.huduser.gov/portal/portal/sites/default/files/pdf/2024-AHAR-Part-1.pdf#page=73)

McKinney–Vento includes children sharing housing due to housing loss or hardship, in hotels or motels, shelters, and places not ordinarily used for sleeping. Living-situation data are education records, not directory information. NCHE’s ED data summary reports 1,548,191 public-school children and youth experiencing homelessness (CYEH) in SY 2023–24, including preschool ages 3–5, K–13, and ungraded students; 1,150,630 were doubled up at first identification. SEAs report annually through EDFacts. [42 U.S.C. §§11432(g)(3)(G), 11434a](https://uscode.house.gov/us/usc/t42/chapter119-subchapterVI-partB.html) · [NCHE, SY 2021–22 to 2023–24 data summary, pp. 6–10, 16](https://nche.ed.gov/wp-content/uploads/2026/03/Education-of-CYEH-in-the-United-States-data-summary-for-school-years-2021-22-to-2023-24.pdf)

FS 118 says counts are cumulative: a student is counted once per LEA attended while homeless, and once in SEA totals. HUD’s youth section excludes unaccompanied youth temporarily living with friends or family. Unit, age, time, definition, and observation differ. [NCHE, FS 118 guide, pp. 2–3](https://nche.ed.gov/wp-content/uploads/2026/05/fs_118.pdf) · [HUD 2024 AHAR, §4.1](https://www.huduser.gov/portal/portal/sites/default/files/pdf/2024-AHAR-Part-1.pdf)

A California youth-homelessness report compares a narrower subset: unsheltered school-identified youth, closer to PIT. It still flags differences in time, age, household composition, and school enrollment. Comparison is descriptive; subset and limits must be explicit. [We Count California, “Special Topics,” p. 36](https://www.library.ca.gov/wp-content/uploads/2021/08/WeCountCalifFinal.pdf#page=38)

## Local implementation and bounded gap

`policy-engine/src/polisyos/runtime/quality/policy_target_reachability.py::_basis` (583–638) binds one decision, selected cohort, members, population reference, and world scope. `execute_policy_target` runs Foundry families and persists results (889–929); `read_policy_target` recomputes `PolicyTargetOutcomeOverlap` for the same cohort across programs in one world (1070–1156). `test_native_thousand_person_joint_program_and_control_overlap` asserts that 25 of 1,000 people are reached by A and B (`policy-engine/tests/unit/runtime/quality/test_policy_target_reachability.py`, 1095–1322).

`ContextCandidateProfile.read_policy_target_for_case` reopens a bound result for one recipient (`policy-engine/src/polisyos/runtime/http/routes/context_candidates.py`, 353–377). Its test rejects a changed population or window (`policy-engine/tests/unit/runtime/http/services/control/test_context_policy_target.py`, 402–435). This consumer handles the same cohort, not HUD-to-school comparison. The whole cross-standard relation is `absent/unallocated` in this inspected path: no source pair reaches an actual consumer. The wider repository was not mapped.

Pandas 3.0.6 is a comparator if an institution lawfully supplies true person keys. `_validate_validate_kwd` checks uniqueness for `validate="one_to_one"`; `indicator=True` on an outer merge labels `left_only`, `both`, and `right_only`. Separate `test_validation` rejects duplicates; `test_merge_indicator_multiple_columns` checks the partition. Pandas warns null join keys can match, so require non-null keys first. This establishes no identity, legal scope, or outcome equivalence. Source and tests were read, not run. [pandas 3.0.6 merge implementation](https://github.com/pandas-dev/pandas/blob/v3.0.6/pandas/core/reshape/merge.py#L1828-L1898) · [pandas 3.0.6 merge tests](https://github.com/pandas-dev/pandas/blob/v3.0.6/pandas/tests/reshape/merge/test_merge.py#L1036-L1166)

## Inference and recommendation

The totals differ by 1,399,953; their ratio is about 10.44, not a coverage ratio. In a hypothetical common 100-person universe, margins A=40 and B=30 permit intersection [0,30] and union [40,70]. National totals do not establish that common universe, so these bounds do not apply to them.

A rival normalizes both labels to “homeless children,” divides totals, and allocates services from the difference. That collapses distinct authorities and windows into one claim. Reuse the measured-decision and CAS readback path; add a purpose-bound scope relation only if it can change a real decision. Bind each source’s issuer, definition/version, unit, age frame, geography, observation window/process, coverage limits, release and knowledge times, and lineage. Return `comparable_for_descriptive`, `aggregate_only`, `paired_comparison_required`, or `not_comparable`; keep overlap `not_established` until supported. Use allowed aggregate cross-tabs to allocate measurement. Student-level linkage requires an institution-approved FERPA basis; federal law generally bars disclosure of personally identifiable education records without consent, subject to exceptions. [20 U.S.C. §1232g(b)](https://uscode.house.gov/us/usc/119-154/t20/s1232g/). No local legal determination is made here.

The system can recommend measurement for a decision-sensitive gap. Agencies retain authority for their counts, eligibility rules, and disclosure permissions; PolicyOS cannot allocate statutory benefits.

## Distinguishing test and falsifier

Without paired rows, a synthetic common-universe frame with A=40 and B=30 must return [0,30], not a guessed intersection. An independently reconciled aggregate intersection should narrow the interval only as far as its authority and scope allow. Negative control: relabel unchanged school data as a single-night under-18 count. The verifier must reject the scope claim and retain `not_comparable`; labels cannot change observations. Duplicating a HUD release under another document ID must not increase evidence independence. This proposed replay was not run.

Falsify the extension if an existing consumer already binds both source scopes and a lawful verified intersection, or if every admissible overlap bound yields the same choice. Then no extra measurement is needed.

Pattern pass: P01/P02/P12 mark the absent cross-source producer-to-consumer chain; P03/P04 preserve scope and mixed status; P05/P32 preserve issuer authority and resolved evidence; P07/P08 bind rules and time roles; P10/P37/P38 require a property-level discriminator; P14/P35 prevent source duplication and unsupported totals. Reuse measured-decision readback; add a two-source scope artifact only when a real decision depends on it. The relation remains `absent/unallocated` until producer, consumer, and semantic test establish it.
