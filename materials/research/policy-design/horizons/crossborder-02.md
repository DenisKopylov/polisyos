# Cross-border veterinary equivalence is scoped by direction and measure

## Decision

Should a trade-related claim use one country-pair equivalence flag, or a versioned relation keyed by importing and exporting authority, product, health measure, risk condition, and direction, with each consignment certificate attached separately? Recommend the scoped relation through the existing claim and export path. This concerns veterinary and sanitary controls for animal products. Laboratory recognition under technical conformity assessment is outside this case.

## Confirmed source record

WTO SPS Article 4 provides for acceptance of an exporting Party’s different measure when it objectively demonstrates that it achieves the importing Party’s appropriate health protection. The EU–New Zealand animal-products agreement allows equivalence by sector or part, control system or part, or specific legislation, inspection, or hygiene requirement. Its process identifies the measure, importing Party’s risk and protection level, exporting Party’s demonstration, and importer’s determination. Direction is part of the record. ([WTO SPS Agreement, Article 4](https://www.wto.org/english/tratop_e/sps_e/spsagr_e.htm), [EU–New Zealand agreement, Articles 7–9 and Annex V, consolidated to 2015](https://eur-lex.europa.eu/eli/agree_internation/1997/132/2015-04-01/eng/pdf))

The agreement has actual maintenance records. Decision 1999/837/EC says equivalence had been agreed in principle for additional products, amends Annex V, and adds a procedure for Joint Management Committee recommendations. Decision 2015/1084 later approves replacement Annexes II, V, VII, and VIII following bilateral committee review. Annex V has separate EU-to-NZ and NZ-to-EU columns. For “Fresh Poultry Meat,” poultry animal-health measures are `No` EU-to-NZ and `Yes (3)` NZ-to-EU. Public-health measures are `Yes (1)` EU-to-NZ and `NE` NZ-to-EU. The glossary defines `Yes (3)` as compliance with the importing Party’s requirements, `NE` as not evaluated, and `Yes (1)` as agreed equivalence with an agreed model attestation. The 2015 row is a dated record. A live use must resolve the applicable Annex V version. ([Council Decision 1999/837/EC](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=celex%3A31999D0837), [Commission Implementing Decision (EU) 2015/1084, Annex V](https://eur-lex.europa.eu/legal-content/EN/TXT/?toc=OJ%3AL%3A2015%3A175%3ATOC&uri=uriserv%3AOJ.L_.2015.175.01.0045.01.ENG))

Decision 2026/1936 sets the EU entry-certificate route for NZ consignments. A `Yes-1` Annex V entry uses its agreed model with specified attestations. Where equivalence has not been established and EU law sets certification requirements, the relevant EU model applies. National health requirements continue where harmonised rules do not exist. The decision also has a transition for older certificates and a post-departure certificate route for listed certification-system-equivalent products. ([Commission Implementing Decision (EU) 2026/1936, Articles 1–3](https://eur-lex.europa.eu/legal-content/EN/ALL/?uri=CELEX%3A32026D1936))

## Confirmed PolicyOS path

`ClaimRecord` in `policy-engine/src/polisyos/scientist/evidence/claims/models.py` carries `obligation_refs`, evidence refs, support status, and publishability. `policy_grounding.py::_claim_support_assessment_for_claim` calls `evaluate_claim_support()` in `policy-engine/src/polisyos/scientist/validation/claim_support.py`. That helper satisfies legal norm and scope predicates from present reference or scope values. It does not resolve an Annex V row, distinguish importing and exporting authorities, or check a certificate against product and conditions. `ClaimLedgerExportService.export()` resolves and validates a current owner head, and its audience projection preserves obligation and evidence refs. This is a real consumer surface for claim evidence. A scoped source and unit-test search found no SPS-specific producer or comparison path.

## Inference and proposal

The missing link in this inspected path is a resolved, versioned obligation-to-measure comparison reaching a consignment-certificate consumer. Its scoped capability state is `bridge_missing`, `verification_missing`, and `semantic_test_missing`. The existing claim and export spine is a reuse point.

A country-pair flag is simpler and hides the matrix’s mixed directions and measures. A typed evidence relation costs more data and keeps each decision inspectable. Extend the claim spine with source-bound Annex V rows carrying direction, authorities, product and species, animal or public-health measure, status code, special condition, source version, and effective and receipt times. Keep each consignment separate with its ID, origin, product classification, certificate model and rule version, issue and departure times, and attestations. Preserve source status codes rather than converting them to a boolean.

A reviewer view would place direction and applicable version above one row per product and measure. Each status opens its source and conditions. A separate consignment panel shows the certificate model and attestations. Missing classification, unresolved version, or absent certificate stays visible as limited or unresolved. The output supports a scoped claim and audit export. It records the cited authority position and evidence match. It does not recognise equivalence, issue certificates, clear border entry, or set a publication result.

## Discriminating replay

Use the dated Annex V row for fresh poultry meat. With product and rule version fixed, compare NZ-to-EU with EU-to-NZ and keep animal health separate from public health. The expected matrix is `Yes (3)` and `NE` for NZ-to-EU, then `No` and `Yes (1)` for EU-to-NZ. Attach a synthetic certificate record for one NZ consignment. It may describe that shipment and its attestations. The public-health `NE` cell remains unchanged. Apply the 2026 certificate rule only after resolving Annex V version and applicable product requirements. This proposed replay was not run.

The negative control changes a display label or row order while preserving authority, direction, product, version, and measure. Neither matrix result should change. Falsify the recommendation if a current consumer already resolves the current Annex V row, preserves mixed direction and measure results, and checks the separate certificate model and attestations under that version while passing the negative control.

## Pattern pass

P01/P02 cover producer-to-consumer bridging. P04 covers mixed status composition. P05 keeps a projection from becoming authority. P07/P08 preserve rule and time versions. P10/P32 require semantic adequacy and resolved evidence. P37/P38 require the deciding predicate and product-direction discriminator to be constructed from source evidence. The missing labels above describe the inspected claim path only and do not establish repository-wide absence.
