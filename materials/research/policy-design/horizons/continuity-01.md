# Equal receipt counts can conceal a missing obligation

**Decision.** Should a team self-audit report completion when its receipt-row count equals the obligation count? Keep counts as progress information. A scoped completeness claim needs a keyed reconciliation at a frozen cut, plus a separate check that the obligation denominator covers its declared source scope.

## Confirmed PolicyOS path and gap

`runtime/quality/obligation_coverage.py::build_coverage_envelope` binds the canonical confidence registry to a semantic ledger. Its assessment is only `known_incomplete` or `open_world_unresolved`. It fixes `searched_sources=()` and `source_cutoff_state=not_established`, and names `independent_coverage_producer_missing`. `evaluate_protected_action` blocks. The envelope explicitly disallows bounded or world completeness.

A fresh read passes through `ConfidenceLedgerRiskSpendProjectionService.get` and the authenticated `GET /governed-projections/confidence-ledger-risk-spend` route. `test_real_owner_artifact_reaches_available_domain_projection` reads the owner source and asserts `open_world_unresolved` and `not_promoted`. This is a visible negative-coverage path for confidence-ledger classes. It accepts no institutional obligation instances or receipt rows. `producer_missing` is established for positive independent coverage in this inspected route. The finding is local to that route.

Prior notes cover partition retries in [partition-06.md](partition-06.md), worker/workflow contribution in [autonomycheck-00.md](autonomycheck-00.md) and [craft-00.md](craft-00.md), and service intake gaps with duplicate requests in `interactions/continuity-02.md`. Here the question is per-obligation reconciliation and whether the team roster omitted an in-scope duty. The synthesis and `followup.md` warn that totals can conceal different histories, but do not define this join.

## Evidence and limits

The Census Bureau describes the 2020 Post-Enumeration Survey as an independent sample matched case by case to census records. Estimates report 94.4% correct enumerations, 2.2% erroneous enumerations including 1.6% duplicates, and 18.8 million omissions. These opposing errors show why net totals alone cannot establish coverage. PES estimates a household population under explicit exclusions, so it is not a row-level truth set for another institution’s duties. ([PES overview](https://www.census.gov/programs-surveys/decennial-census/about/coverage-measurement/pes.2020.html), [coverage estimates](https://www.census.gov/newsroom/press-releases/2022/2020-census-estimates-of-undercount-and-overcount.html))

The Census matching assessment describes comparing an independent address list with census records to find matches, duplicates, and nonmatches. Its estimation design names dual-system independence assumptions and search-area limits. Independent coverage needs its own method, denominator, and unresolved-case accounting. ([matching assessment](https://www.census.gov/programs-surveys/decennial-census/decade/2020/planning-management/evaluate/eae/2020-operational-assessment-report-pes-ihu.html), [2020 PES design](https://www2.census.gov/programs-surveys/decennial/coverage-measurement/pes/2020-pes-estimation-design.pdf#page=28))

Pandas’ `MergeOperation._validate_validate_kwd` checks one-to-one key uniqueness before merging. Its guide example raises on duplicate right-side keys with `validate="one_to_one"`, while `one_to_many` accepts them intentionally. The example also shows join-origin indicators. This is useful cardinality machinery, though it cannot decide whether two rows are retries of one issuer receipt or distinct competing records. ([merge implementation](https://github.com/pandas-dev/pandas/blob/main/pandas/core/reshape/merge.py), [merge example](https://pandas.pydata.org/docs/user_guide/merging.html#merge-key-uniqueness))

## Proposed cut and discriminator

Freeze source, rule edition, scope, and time cutoffs before reconciling. The obligation key should include institution, instrument/version, obligation instance, subject or cohort, jurisdiction, required act, and applicable interval. Pin `effective_at` and `known_at`. Receipts retain issuer, institution-assigned receipt ID, content hash, subject/scope, issue/effective/received times, and verifier provenance. A worker `attempt_id` remains separate from institutional identity.

Exact fixture: four obligations are due by 18:00 UTC on 30 June under one rule version. The team summary has four receipt rows: one valid receipt for O1, one for O2, none for O3, and two O4 rows with the same issuer receipt ID and content hash but different retry IDs. The summary says 4/4. A keyed join says O1 and O2 match, O3 is missing, and O4 is one institution receipt delivered twice. Preserve both retries in history and count one receipt. If O4 instead has two issuer IDs or different signed content, retain competing records and leave O4 contested.

A separate, independently owned complete source register lists O1–O5. It reveals O5 missing from the team’s denominator, which the two-way receipt join cannot find. A sampled source, shared extraction lineage, or unresolved issue range leaves coverage `not_established`. A receipt for O3 received after `known_at` creates a late-evidence record or a new cut, preserving what the earlier reader knew.

The count summary remains useful for throughput. The keyed join exposes missing, unexpected, duplicate-delivery, competing, and out-of-cut rows. Third-source coverage can reveal omissions from the roster within a reconciled source scope. Recommend those as separate read-only evidence, extending the existing owner only when real institution-bound inputs exist. Show raw counts, unique matches, each exception, source-cut status, and needed evidence. Reconciliation creates a new pinned read. Institutions issue and accept receipts. PolicyOS asserts only the evidence relation for the named scope and cut.

## Experiment, control, and falsifier

Compare the count summary, keyed join, and third-source coverage on the fixture. Expected results are 4/4 raw counts, two direct matches, one missing obligation, one duplicate delivery, and one denominator omission. Negative control: one valid receipt per O1–O4, reordered rows, and changed retry IDs. The result stays four unique matches. Remove the independent register in another control. Two-way findings remain while denominator completeness stays unresolved. These probes were not run.

Falsify the local gap if a fresh consumer already resolves a complete institution-bound roster and receipt set at a frozen cut, catches the equal-count mixture, and exposes out-of-roster duties. Falsify the recommendation if a representative complete source corpus yields no decision-changing keyed findings or if distinct competing receipts collapse as retries.

**Pattern pass.** P01/P02 cover the chain and bridge. P04/P05 cover status composition and authority purpose. P07/P08 bind rule version and distinguish event from knowledge time. P09 keeps gaps owned. P10/P12/P14 address semantic adequacy, producer handshake, and evidence independence. P35/P37/P38 require a complete denominator, predicate provenance, and an equal-count divergent fixture. The current negative envelope remains valid within its declared limit. No completeness or promotion authority is proposed.
