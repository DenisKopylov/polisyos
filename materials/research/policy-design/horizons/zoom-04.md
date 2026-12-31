# Keep small island scopes findable when overview geometry is simplified

## Decision

With authority and boundary vintage fixed, should an overview preserve every polygon or pair simplified geometry with a bounded locator ledger keyed by scope ID? Prefer the ledger alongside scale-specific geometry. All rings may remain subpixel. A locator is navigational only.

## PolicyOS path

`policy-engine/src/polisyos/fabric/connectors/sources/geojson.py::GeoJSONConnector.fetch` emits geometry JSON, feature ID, type, CRS, source location, and content hash. Its `feature.get("id", index)` fallback is order-based. The connector has no typed authority ID, boundary vintage, or multipart-component membership, and passes geometry through unsimplified.

`policy-engine/tests/unit/fabric/connectors/sources/test_connector_family_expansion.py::test_geojson_connector_preserves_crs_and_lineage` checks one Point and its source ID, geometry, CRS, and lineage. Multipolygon component survival and map selection carry `semantic_test_missing`. The dashboard `runs.coverageMap` route targets `coverage-caveat-panel`, and `PublicationPacketPanel.tsx` shows unavailable source coverage. These inspected paths include a geometry producer, but no supported policy geometry reader or authority-bound ID-to-component join. The authority-bound locator capability is `absent/unallocated`.

## Simplification and topology

In Mapshaper v0.8.32, `finalizeSimplification` calls `keepEveryPolygon` when `keep_shapes` is enabled. `protectShape` selects the ring with the largest original bounding-box area, then `protectPolygonRing` restores removed vertices until that ring has positive area. This preserves the largest ring while other multipart components remain eligible for removal. ([pinned `finalizeSimplification`](https://github.com/mbloch/mapshaper/blob/v0.8.32/src/commands/mapshaper-simplify.mjs), [`protectShape` and `protectPolygonRing`](https://github.com/mbloch/mapshaper/blob/v0.8.32/src/simplify/mapshaper-keep-shapes.mjs#L22-L63))

The pinned guide demonstrates `mapshaper islands.geojson -simplify 5% keep-shapes -o islands-simplified.geojson`. `min-vertices=6` preserves the shape of protected rings that survive. Its guarantee applies to protected rings. Whole-component retention remains subject to simplification and shared-arc topology, which can couple the vertex floor across rings. ([Mapshaper v0.8.32 simplification guide](https://github.com/mbloch/mapshaper/blob/v0.8.32/docs/guides/simplification.md))

Visvalingam and Whyatt compare effective-area generalization on two coastlines. Their research concerns line representation across scales. Estkowski and Mitchell's polygon-subdivision research treats an island becoming land as a topology error. That topology invariant concerns land-water adjacency, while screen legibility and component discovery concern overview use. ([Visvalingam and Whyatt, 1993](https://doi.org/10.1179/000870493786962263), [Estkowski and Mitchell, 2001](https://doi.org/10.1145/378583.378612))

Mapbox GL JS provides a map-product interaction example. A click on a registered layer or featureset delivers the rendered feature to its handler. Keyboard arrows pan by 100 pixels, and `+` and `-` zoom by one level. A scope ledger enumerates components that have no rendered hit target. ([Mapbox interactions](https://docs.mapbox.com/mapbox-gl-js/guides/user-interactions/interactions/), [keyboard controls](https://docs.mapbox.com/mapbox-gl-js/api/handlers/#keyboardhandler))

## Proposed interaction

Keep authority ID, issuer and evidence reference, boundary vintage, geometry artifact and hash, CRS, component membership, simplifier version, and display scale separate. Bind a component to an authority-supplied ID when available. Otherwise bind its display ordinal to the exact source geometry artifact. If geometry cannot be joined to a verified ID and vintage, mark the row unresolved.

Clicking a visible polygon selects its ledger row and shows ID, vintage, component count, and currentness. A searchable, paged ledger covers the complete named scope set. The map draws only a bounded number of locator symbols. `Tab` reaches search and rows. Arrow keys move among results. `Enter` selects the same scope as a map click. For a hidden island with full geometry and a verified location, selection can pan to its detailed boundary. The row reports unavailable geometry and shows no pin when full geometry is absent. Label each locator as a location, separate from the boundary. Keep the keyboard route usable with reduced motion and no animation. W3C requires keyboard operation for the same or comparable functionality. ([WCAG 2.2 keyboard](https://www.w3.org/WAI/WCAG22/Understanding/keyboard))

The institution remains authority for identity and boundary vintage. PolicyOS can bind those claims, show missing geometry, and keep simplification from changing a policy denominator. Institutional evidence establishes inhabitedness, legal membership, and service access. A locator provides navigation.

## Distinguishing fixture

Hold one synthetic authority ID and 2024-01-01 boundary vintage fixed for a two-part multipolygon. Its main island is 8 km wide. The inhabited offshore component is 120 m wide. At 1:1,000,000 and 96 CSS dpi, the small part spans about 0.45 px and the main island about 30 px. `keep-shapes` may retain the larger-bounding-box part. With both polygons retained, the small area remains hard to see or click at overview scale. At 1:100,000, it spans about 4.5 px. The ledger keeps both members findable at overview and selects detailed geometry when available. When full geometry is unavailable, the row says unavailable and draws no pin.

Change only zoom and simplification threshold. Scope ID, vintage, component count, and policy denominator must stay fixed. A one-part 8 km polygon is the negative control. Its identity and selection stay fixed across scales. This proposed experiment was not run. The recommendation is falsified if an existing route proves every authority-bound component click- and keyboard-selectable at overview, or if full polygon retention keeps every island legible within the same tile and interaction budget.

## Pattern pass

P03/P05 cover the reviewer surface and authority boundary. P07/P08 keep geometry version, boundary vintage, and display scale distinct. P10/P38 prevent rendered area from standing in for membership. P35 requires a complete named source denominator. P37 requires a verified ID-to-geometry join before selection carries scope meaning. The risks are order-based IDs used as authority and a largest-part safeguard mistaken for complete membership. The target is a verified scope record with lossy geometry and a complete keyboard-operable locator as separate projections. Acceptance means identity and membership survive scale changes while unavailable geometry stays explicit.
