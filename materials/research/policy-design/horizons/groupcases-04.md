# One household renewal can carry different member outcomes

**Decision.** When one household renewal covers members evaluated under different programs, should PolicyOS publish one household verdict or preserve the separate member outcomes? Preserve the household as the application unit, then bind each outcome to the person, program, authority, and period that produced it. A household summary should be marked mixed when those rows differ. Eligibility decisions remain with the state.

## Confirmed record and denominators

CMS’s September 2025 *Performance Indicators Sample Households* is an official worked reporting example, not an observed case series. Example 2 describes a mother with a disability and her nine-year-old child. In June 2025 the household returns renewal materials with the requested verification for the child, but not the mother. The child is redetermined eligible for Medicaid-expansion CHIP on July 3. The mother’s account closes on August 30 for lack of response. CMS counts two renewals in the household, one Medicaid non-MAGI and one CHIP. Its August table places one person in “eligibility cannot be established for Medicaid or CHIP,” while the child remains enrolled in CHIP. At the August 31 point-in-time cut, the child is enrolled and the mother is not. [CMS, *Performance Indicators Sample Households*, Example 2 and Table 2, pp. 4–5](https://www.medicaid.gov/medicaid/downloads/sample-household-document.pdf#page=4)

The same file’s Example 1 shows one household application leading to three member decisions across MAGI Medicaid, Medicaid-expansion CHIP, and non-MAGI Medicaid. CMS’s MAGI training manual says to construct a household for each individual applying and notes that family members can have different Medicaid household compositions. Program eligibility is therefore individual and category-specific even when one family submits shared information. [CMS, *MAGI-Based Household Income Eligibility Training Manual*, p. 11](https://www.medicaid.gov/sites/default/files/2020-12/household-composition-and-income-training.pdf#page=11) [CMS, *Medicaid Eligibility Policy*](https://www.medicaid.gov/medicaid/eligibility-policy)

The Morgan example produces different summaries from the same two people:

| Unit | Reading at August 31 | What it supports |
| --- | --- | --- |
| Household | 1 household with at least one enrolled member, 1/1 | A household-any-coverage count, which hides the mother’s lapse |
| Person or applicant | 1 of 2 members enrolled, 1/2 | Coverage for this one example, not a population rate or eligibility rate |
| Coverage program | CHIP 1/1 enrolled; Medicaid 0/1 enrolled | Program-specific enrollment; the Medicaid row remains “eligibility cannot be established” |

These are alternative estimands. “One household retained coverage” and “half of members retained coverage” are both true here, while the Medicaid closure does not establish that the mother failed the substantive eligibility test. The CMS document supplies a one-household, two-member worked denominator. It supplies no frequency estimate.

Census ACS PUMS documentation supports separate weighted household and person estimates: `WGTP` weights housing units or households, and `PWGTP` weights people. The 2024 PUMS `HINS4` field records Medicaid, Medical Assistance, or another means-tested government plan. Those survey fields describe reported coverage, not individual eligibility decisions, and the category does not isolate CHIP. I did not run a PUMS analysis. [2024 ACS PUMS User Guide, pp. 6 and 10](https://www2.census.gov/programs-surveys/acs/tech_docs/pums/2024ACS_PUMS_User_Guide.pdf#page=6) [2024 ACS PUMS variable documentation](https://api.census.gov/data/2024/acs/acs5/pums/variables.html)

## Closest local path and missing link

`SelectedEntityAxis` in `policy-engine/src/polisyos/core/contracts/entity_axis.py` binds a typed, finite member list to a selected source view. `build_selected_source_entity_axis` and `reconcile_entity_axis` in `policy-engine/src/polisyos/foundry/data_plane/entity_axis.py` derive and replay membership from the selected bytes. The contract limits the result to a candidate source view or caller-declared axis, and keeps `model_selection_status` at `not_established`. `test_selected_view_axis_is_recomputed_by_a_fresh_reader` in `policy-engine/tests/unit/foundry/data_plane/test_entity_axis.py` checks canonical member identity and fresh-reader recomputation. This supports scoped membership. It does not establish which member has which state-issued program decision.

`ClaimRecord.evidence_refs` and the claim-ledger CAS helpers can carry and persist evidence references. The inspected path does not bind an issuer-produced member-by-program determination, its verification status, and its as-known and effective times into a claim projection. For this specific integration, `bridge_missing`, `consumer_missing`, and `semantic_test_missing` remain accurate. State adjudication is externally owned.

## Recommendation and discriminator

Extend the existing member-axis and claim-evidence route around an issuer-provided outcome record. Bind the household application or renewal ID, typed member ID, program and eligibility category, source reference, supplied disposition, effective period, receipt time, rule version, and any missing verification reason. Keep the official status wording intact. A stale or absent mother record should limit her row and the household summary while leaving the child’s CHIP record current. A reader should show the household-level mixed summary first, then each member and program row with source and date. It should offer source opening and prior-period comparison. It should not offer an action to approve or deny benefits.

The distinguishing experiment is the same two-member renewal with only the mother’s verification record removed or made stale. Her row should become unresolved or limited. The child’s CHIP outcome should stay fixed. The household-any-coverage count should remain one, while the member and Medicaid-domain summaries change. Restore the official record and replay the new as-known version. This experiment was not run. The recommendation is falsified if an existing local consumer already resolves official member-by-program outcomes into dated claim rows and preserves this mixed result after removal of one member’s evidence.

**Pattern pass.** P04 requires separating “cannot be established” from a substantive eligibility failure and from current enrollment. P05 keeps state authority on the external decision. P08 binds renewal, effective, and receipt times separately. P10 and P19 guard semantic meaning and member-to-household aggregation. P35 requires named household, person, and program denominators. P37 requires unresolved member evidence to remain visible as such rather than supplying a positive or negative eligibility conclusion.
