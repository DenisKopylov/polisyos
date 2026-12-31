# Preserve exact edge identity when causal traces collide

## Decision

For two admitted causal edges with overlapping rendered hit regions, should a tap follow SVG paint order, curve separation, or a chooser of actual candidates? Recommend a collision-only chooser that reuses the existing edge list. A unique hit keeps direct selection. A multiple hit gathers every matching edge ID and waits for activation. This preserves graph geometry and uses one identity path for pointer, touch, keyboard, and screen reader. The selection remains a candidate display whose authority comes from the validated evidence consumer.

## Confirmed path

`CausalTab` passes `onEdgeSelect` to `CausalGraphSvg`, resolves one selected edge by ID, and returns focus to an edge-list button when selection began there. `CausalEdge` draws a cubic path with an invisible 12-unit hit stroke and sends one `onClick(edge.id)` from its group. `CausalGraphSvg.handleEdgeClick` stores just `selectedEdgeId`. With the callback present, the SVG adds buttons whose names include endpoints, status, and ID. `CausalGraphSvg.test.tsx` covers pointer selection and keyboard Enter selecting the same unique edge.

`CausalTab.asCandidateCausalGraph` strips richer edge fields, assigns `unidentified`, and excludes repeated edge IDs and ambiguous node IDs. This does not establish same-adjacency parallel-edge support. `CausalEdgeData` has an ID, endpoints, and candidate status, with no evidence reference. The candidate path can resolve a local ID without showing durable graph or evidence identity. `EdgeDetailPanel` displays endpoints, status, estimates, method, transport, and metadata, but has no dedicated ID or evidence reference. `CausalGraphCanvas2D` selects nodes only and has no production caller. `CompareGraphsPanel` renders SVG without the callback, so it has no edge list.

Earlier `charts-01` preferred a claim-conditioned inspector with an edge list. `zoom-04` concerned hidden geography. This case tests collision identity.

SVG 2 dispatches a pointer event to the topmost graphics element under the pointer. One SVG click cannot nominate every overlapping group. [SVG 2 hit testing](https://www.w3.org/TR/SVG2/interact.html) WCAG 2.2 requires keyboard operation and at least 24 by 24 CSS pixel pointer targets, with an equivalent same-page control allowed for dense essential displays. [WCAG 2.2 keyboard](https://www.w3.org/TR/2023/REC-WCAG22-20231005/#keyboard) [WCAG 2.2 target size](https://www.w3.org/TR/2023/REC-WCAG22-20231005/#target-size-minimum)

Cytoscape.js provides an analogue in `eles.hit(point, { isTouch: true })`. Its source delegates to renderer `hitTestAt`, and the API documents candidates ranked topmost first. The docs warn that its touch thresholds can differ from the actual renderer click. The merged Playwright test checks a point hit and distant miss on a node, not colliding edges. [Cytoscape.js `eles.hit()`](https://js.cytoscape.org/#collection/hit) [implementation](https://github.com/cytoscape/cytoscape.js/blob/97feb9fb1d70a5e7c02f144ed6f6cfd72c3b7e42/src/collection/filter.mjs#L1735-L1743) [matching test](https://github.com/cytoscape/cytoscape.js/blob/97feb9fb1d70a5e7c02f144ed6f6cfd72c3b7e42/playwright-tests/renderer.spec.js#L2975-L2994)

## Interaction proposal

Hit-test in rendered coordinates with the current zoom transform against the visible edge shapes. One matching edge selects directly. Two or more leave `selectedEdgeId` unset and open a static labelled “Choose edge” list beside the graph on desktop or docked below it on touch. Each candidate button shows localized endpoints, graph artifact/version, edge ID, evidence reference, and relation state. Activating one routes that exact ID through the existing selection path. `Escape` cancels and returns focus to the persistent edge list. One tap followed by ordinary button activation is enough. [WAI guidance on pointer gestures](https://www.w3.org/WAI/WCAG22/Understanding/pointer-gestures.html)

Keep the keyboard edge list available when hits are unique. `Tab` reaches each candidate, `Enter` or `Space` selects, and the detail panel repeats the chosen artifact and edge identity. Screen readers should announce the same label, ID, and evidence reference. If a candidate’s evidence is unavailable, retain its row with that state. If its relation is contested, preserve that status and separate references. Do not borrow a sibling edge’s evidence or collapse `unidentified` into `contested`.

Curve separation is the rival. It can make distinct established relations visible when lane geometry carries no meaning. It can also imply a spatial distinction the causal model did not assert, create misleading crossings, and leave screen-reader identity unresolved. For accidental overlap, choosing among actual hit contenders keeps meaning in the records and lets the existing accessible edge list serve as the equivalent control.

## Distinguishing fixture

Use a producer-valid graph fixture with two unique IDs and different endpoint pairs whose paths share one touch-sized region. Do not manufacture same-endpoint duplicates. Tap the overlap. The chooser must show both IDs. Select edge B and check that the panel and returned state contain B’s graph version and evidence reference. Then use `Tab` plus `Enter` on edge A and check for the same identity match. Mark B contested in one run and give it an unresolved evidence reference in another. The chooser must preserve those conditions and must not show A’s evidence for B.

The ordinary control is one isolated edge. One tap should open its details directly, and its identity should survive zoom and layout changes. This experiment was not run. Falsify the recommendation if a production-valid overlap cannot return both candidates, if candidate order silently selects an ID, or if touch, keyboard, and screen-reader routes return different artifact, edge, or evidence identities.

## Pattern pass

`P03` and `P05` cover the identity projection and the candidate/authority boundary. `P08` keeps graph version and time context tied to selection. `P10` and `P38` require a semantic collision probe because paint order is only a hit-test proxy. `P32` requires evidence refs to resolve and content-bind before they support a stronger claim. The route has `bridge_missing` for evidence identity in its candidate projection, `surface_missing` for showing it in details and for collision choice, and `semantic_test_missing` for a multi-hit identity round trip. The smallest extension is a chooser over existing IDs and buttons plus a bound evidence reference.
