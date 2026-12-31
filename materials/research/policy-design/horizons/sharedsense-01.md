# A rounded mile display cannot own a meter cutoff

Candidate research.

## Decision

Compare an admitted quantity with a threshold in a common, rule-scoped unit before presentation conversion or rounding. For a `>= 1000 m` comparator, 999 m is below, 1000 m is at, and 1001 m is above. NIST's mile factor gives about 0.62075, 0.62137, and 0.62199 mi respectively. At two decimals, each reads `0.62 mi`.

## Confirmed PolicyOS path

`policy-engine/src/polisyos/fabric/evidence/decision_data.py:420::from_runtime_quantity` copies a Runtime quantity's point and `UnitRef` into `FabricQuantityValue`, alongside lineage, quality, time, and replay evidence. The dashboard hook `policy-engine/apps/runtime-dashboard/src/api/hooks/useRunFabricDecisionData.ts:69::fetchRunFabricDecisionData` validates the response temporal scope. `fabricDecisionDataToQuantityValue` in `policy-engine/apps/runtime-dashboard/src/shared/ui/quantity/fabric-decision-data.ts:12` copies point and unit into the shared reader.

`formatQuantityValue` in `policy-engine/apps/runtime-dashboard/src/shared/ui/quantity/quantity-format.ts:17` formats the given point with `Intl.NumberFormat`; `formatUnit` reads its display text or code. There is no unit conversion in this formatter. `Quantity.tsx:102` maps `precision` to `maximumFractionDigits`. The component uses that formatted text in its default accessible name at line 115. `ProvenancePopover.tsx:161,246` formats the point again with default precision. The inspected component has no clipboard action.

The closest run comparator is `policy-engine/src/polisyos/runtime/http/services/compare.py:233::_units_compatible`, which requires equal unit code and system. `_delta_for_metric` at line 250 subtracts raw points and keeps the first unit on the absolute delta. Same-unit meter differences survive. Meters and miles are not converted. No physical threshold is joined to this `Quantity` path. The separate `policy-engine/apps/runtime-dashboard/src/features/runs/domain/operatorCraft.ts:899::buildThresholdImpact` rounds a reviewer confidence threshold to two decimals before comparing scores. That is a distinct, reviewer-only rule.

`Quantity` exposes lineage status, freshness, profile binding, time, and provenance. The Fabric adapter sets freshness to `unknown` while carrying source status and time. It receives no threshold or comparison relation. The unit-aware threshold capability is `absent/unallocated` here. This is separate from `charts-02`'s effect estimand and uncertainty, `zoom-07`'s temporal reduction, and `accuracy-02/-06`'s solver tolerance and strict constraint semantics.

## Evidence and options

NIST Handbook 44, 2024 Appendix C lists 1 mi as 1609.344 m. ECMA-402 treats `maximumFractionDigits` as a rounding boundary and defaults `roundingMode` to `halfExpand`. These are display rules. They do not define how a policy cutoff is compared. [NIST Handbook 44, Appendix C, Units of Length](https://www.nist.gov/system/files/documents/2024/01/14/NIST%20HB%2044%202024%20Appendix%20C%20General%20Tables%20of%20Units%20of%20Measurement.pdf#page=10) · [ECMA-402, SetNumberFormatDigitOptions](https://tc39.es/ecma402/#sec-setnfdigitoptions)

UCUM supports unambiguous electronic communication of quantities with units. NLM documents a converter that decomposes units to base units and rejects incompatible properties. Its up-to-eight-significant-digit result does not establish any institution's allowed tolerance. [UCUM overview](https://ucum.org/about) · [NLM UCUM converter documentation](https://ucum.nlm.nih.gov/ucum-service.html)

The tagged `convert-units` OSS `Converter.to` function converts through unit anchors and rejects incompatible measures. Its README gives a converted numeric result before choosing any formatter. This is a useful separation of conversion and display, with no threshold binding or PolicyOS authority claim. [convert-units v3.0.0-beta.7 `Converter.to`](https://raw.githubusercontent.com/convert-units/convert-units/v3.0.0-beta.7/src/convert.ts#L117-L186) · [upstream conversion examples](https://raw.githubusercontent.com/convert-units/convert-units/v3.0.0-beta.7/README.md#L49-L74)

One remedy raises display precision or shows the source unit. It can expose this pair, yet any finite precision can still merge closer values. The other adds a typed relation to the comparison producer. Prefer that extension to the existing comparison owner. Reuse its same-unit check. For unlike units, require a resolved conversion with unit identity and provenance. Return `below`, `at`, `above`, or `not_comparable` with the source quantities, comparator, scoped threshold, rule version, and temporal refs. Leave `Quantity` responsible for rendering the values and relation.

## Interaction and probe

Show the value and unit, named comparator and threshold, and relation together. “0.62 mi; below 1000 m threshold” should include `999 m` in the accessible name and detail view. If the rule is stale or a conversion is ungrounded, keep the observation and show “not comparable” with its reason. A future copy action should carry the same source value, unit, threshold, relation, and scope. WCAG 4.1.2 requires control names, roles, values, and changing states to be programmatically available. [W3C Understanding WCAG 4.1.2](https://www.w3.org/WAI/WCAG22/Understanding/name-role-value)

Proposed, not run: admit verified 999 m, 1000 m, and 1001 m readings against a versioned `>= 1000 m` rule. Convert only the display to miles at two places. The displayed values may match while relations remain below, at, and above. Changing locale or precision must leave relations unchanged. As a negative control, make the rule stale or remove its unit binding. Preserve each measurement and return `not_comparable`. The recommendation is falsified if an existing persisted comparison already binds this comparator, unit conversion, and time scope and preserves its relation through visible, accessible, and copied readback.

Pattern pass: P03 asks whether external readers can inspect semantic detail. P04 composes below, at, above, stale, and unavailable states. P05 keeps the projection descriptive. P07 binds rule version. P08 binds observation and validity times. P10 requires semantic adequacy. P37 classifies the gate predicate. P38 names rounded display as a divergent proxy. The existing unit equality is `recomputed` by `_units_compatible`; the exact conversion threshold join is `not_established`. Keep comparisons in source units until the owning rule and any conversion are bound. This gap is disproved if the current consumer already reads a persisted relation with its comparator, unit, and time scope. No tests or experiments were run.
