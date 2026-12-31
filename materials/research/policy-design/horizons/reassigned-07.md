# Separate premises, operators, inspections, and rating visibility

## Decision

When an FHRS row changes name or identifier, should an auditor carry its rating forward using an address, name, or FHRSID match? Keep four linked claims separate until evidence joins: premises continuity, food business operator (FBO), inspection identity and date, and publication state. Reuse PolicyOS source-admission and current-use checks, adding only a bridge for FSA and local-authority identity events. The question is whether a public PolicyOS rating claim remains admissible, not how to rate businesses or handle food.

## Confirmed observations

The FSA Brand Standard Version 8, March 2025, Q15 gives a direct branch. A change of FBO makes the establishment new, removes the prior FBO’s rating from the public site, and displays the new establishment as awaiting inspection until its first rating. A name-only change under the same FBO gets a new sticker name and keeps the rating. A move to new premises creates a new establishment and rating at the first intervention. [FSA Brand Standard, Version 8, Q15](https://www.food.gov.uk/sites/default/files/media/document/Version%208%20Brand%20Standard%20-%20for%20FSA%20website%20March%202025%20.pdf#page=20)

The FSA open-data page says a rating reflects standards on the date of local-authority inspection or visit. FHRSID is generated from LocalAuthorityBusinessID and LocalAuthorityCode. A new local ID creates a new FHRSID, while reuse, including for a new registration, can retain it. Public fields include business name, address, rating value, RatingDate, RightToReply, and NewRatingPending. Awaiting Publication denotes an appealed rating under local-authority determination. NewRatingPending denotes uploaded data inside notification or appeal periods. Daily files and live data update as authorities upload and publish. Rows record a dated administrative result. Operator changes and premises crosswalks need other evidence. [FSA UK food hygiene rating data API](https://ratings.food.gov.uk/open-data?lang=en-US)

The FSA status notice dated 1 December says East Lindsey plans a 14 December 2026 upload because its database change will alter establishmentIDs and FHRSIDs. The open-data index lists its file updated on 30 December. Neither page gives a per-establishment crosswalk or posted completion event. This is the reverse control because identifier churn can be administrative. [FHRS system status](https://api.ratings.food.gov.uk/Help/Status) · [East Lindsey open-data listing](https://ratings.food.gov.uk/open-data?lang=en-US)

V1 detail lookup uses FHRSID; V2 calls require a version header. Persist identifier and schema version with each snapshot. Neither establishes FBO continuity. [FHRS API V1 developer guide](https://ratings.food.gov.uk/open-data-resources/documents/api-guidance.pdf#page=18) · [FHRS API V2 Help](https://api.ratings.food.gov.uk/Help)

## Current PolicyOS path and missing link

The nearest snapshot consumer is `policy-engine/src/polisyos/runtime/http/services/control/run_lifecycle.py::_validate_control_nl_data_snapshot`. It requires a typed `DataSnapshotRef`, selected CAS profile, accepted schema, selected data ref, and owner lineage before returning the snapshot. `_validate_control_nl_predictive_basis` calls it and recomputes the profile-to-snapshot join. Separately, `policy-engine/src/polisyos/scientist/validation/decision_validity.py::DecisionValidityService.read_source_current_use` revalidates local admission at a fresh owner fence. The validation README explicitly excludes external SQL currentness from that status.

`_validate_control_nl_data_snapshot` establishes selected bytes, schema, and owner lineage. `_validate_control_nl_predictive_basis` recomputes the profile-to-snapshot join. The separate source-admission reader establishes local admission at its owner fence. They cannot establish FBO continuity at one address, premises identity across a new FHRSID, or current external publication. An FHRS producer and bridge from operator or migration evidence to these claims are `absent/unallocated` in this path. The generic owner is not shown defective.

## Recommendation, evidence, and authority

Approach A links by address, name, or FHRSID. It is cheaper, but Q15 and the migration notice show those proxies diverge from FBO continuity. Approach B keeps four relations with separate evidence and time roles. Reuse source admission for a content-bound, versioned FSA snapshot and attach local-authority registration, inspection, appeal, and migration records. Project one row per relation, with `not_established` for a missing join.

Inputs are a dated FSA response, API/schema version, source update time, Brand Standard edition, and local registration, inspection, appeal, or migration records. FSA holds data on behalf of local authorities, so a second view of the same submission is one lineage until independently reconciled. PolicyOS can establish what a source published at a cut and whether its artifact use is current. The FSA and local authority retain rating and appeal decisions. A public auditor sees dates, publication state, and unresolved joins.

## Distinguishing replay

Use one synthetic premises with operator A and rating 5 dated 2 April 2025. A name-only change keeps rating 5 under Q15, the negative control. A second branch changes FBO A to B at the same premises and recycles LocalAuthorityBusinessID. The FSA says reuse can retain FHRSID on a new registration, while Q15 requires A’s rating removed and B to await inspection. Equal IDs therefore fail as an FBO-continuity test. A third branch keeps FBO and inspection fixed while an East Lindsey-style database migration changes FHRSID. Require a verified crosswalk, while preserving the inspection and rating meaning. Set NewRatingPending to true, then Awaiting Publication. Show both states without promoting them to a completed inspection result.

The replay is proposed and unrun. If an existing consumer already verifies operator and migration joins and preserves name-only, FBO-change, and pending-appeal outcomes through currentness revalidation, keep that path. Otherwise extend the source owner with the smallest producer and bridge, then prove that removing the crosswalk blocks only continuity claims. Relevant patterns are P01/P02, P03/P04/P05, P07/P08, P10/P14, and P32/P37/P38. The falsifier is a complete, independently reconciled operator and migration history already consumed by a current PolicyOS claim reader.
