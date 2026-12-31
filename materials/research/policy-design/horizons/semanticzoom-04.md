# Semantic zoom should preserve only verified one-to-one identity

## Decision

For one pinned graph snapshot, the production view should switch tiers discretely. A future, user-triggered camera interpolation is an experiment only for a node with the same resolved identity at both resolutions. When a group splits into members or members merge into a group, show the new representation without morphing and keep the verified containment path in a breadcrumb. Matching label, position, shape, or DOM key does not prove identity. Movement describes viewport navigation only. The artifact digest, valid time, graph claims, and evidence status stay fixed. Cross-version correspondence belongs in [semanticzoom-06.md](semanticzoom-06.md). The same-draft graph continuity study is `interactions/motion-05.md`.

## Confirmed path

In `policy-engine/apps/runtime-dashboard/src/features/causal/components/CausalGraphSvg.tsx::CausalGraphSvg`, nodes and edges feed `computeLayout` and render under one SVG group transform. Fit-to-view uses the container rectangle. Wheel, zoom buttons, and keyboard `+`, `-`, and `0` update that transform directly. `CausalNode.tsx::CausalNode` keys by `node.id`, exposes a tree item, and is referenced by `aria-activedescendant`. Arrow keys cycle visible IDs and Enter opens that node. Existing tests check the target and ignore a removed focused ID. This component has no semantic tier, containment mapping, transition scheduler, or reduced-motion branch. No defect is established.

The repository motion rule in `policy-engine/docs/brand/MOTION.md` says unlisted state changes do not animate. Its inventory excludes graph movement. The current code therefore provides instant zoom. No motion grant follows from this research note.

## Evidence and limits

Heer and Robertson's two controlled experiments used transitions between charts backed by shared data. Their guidance says to respect semantic correspondence and warns that reusing a mark for unrelated data can imply a false relation. This motivates an identity-bound hypothesis, not a graph morph. ([paper](https://sites.stat.columbia.edu/gelman/communication/HeerRobertson2007.pdf#page=4))

Shanmugasundaram, Irani, and Gutwin tested viewpoint changes in node-link diagrams. In their 12-person tree-reconstruction study, error was 26.4% with slow transitions, 30.6% with fast transitions, and 66.7% without transitions. Response time did not significantly differ. The task was navigating the same tree, not verifying a parent-to-member relation. ([study](https://hci.cs.umanitoba.ca/assets/publication_files/2007-GI-Shanmugasundaram-SmoothView.pdf#page=5))

D3 Selection v3.0.0 joins DOM elements by a caller-supplied key. Its duplicate-key test keeps one matching element in update and places duplicates in exit. This proves the join rule, not domain identity. ([source](https://github.com/d3/d3-selection/blob/v3.0.0/src/selection/data.js#L89-L130), [test](https://github.com/d3/d3-selection/blob/v3.0.0/test/selection/data-test.js#L119-L129)) D3 Transition v3.0.1 exposes explicit interruption. Its documentation notes that stopping a parent selection does not stop descendant transitions, which favors one cancellable camera transform if motion is later admitted. ([function](https://github.com/d3/d3-transition/blob/v3.0.1/src/selection/interrupt.js#L1-L7), [control flow](https://d3js.org/d3-transition/control-flow#selection_interrupt))

The WAI-ARIA tree pattern keeps focus on a parent when it opens, then allows a subsequent Right Arrow to enter its first child. W3C's C39 technique recommends suppressing nonessential interaction-triggered motion under `prefers-reduced-motion`. ([tree pattern](https://www.w3.org/WAI/ARIA/apg/patterns/treeview/), [C39](https://www.w3.org/WAI/WCAG22/Techniques/css/C39.html))

## Sequence and distinguishing check

The tier input needs a fixed snapshot ID and digest, tier ID, node and edge IDs, and a content-bound `contains(parent_id, child_ids)` relation with completeness and verifier provenance. Labels, positions, order, and presentation keys cannot supply it.

Use snapshot `S17` with group `G`, “Service access,” and detail nodes `travel-time` and `wait-time`. A verified record binds both children to `G`. The user presses plus or keyboard plus. For a conserved node with the same ID and digest, a future motion-owner-approved candidate could interpolate the camera and fade in a longer label. Any duration must use an existing token from `MOTION.md`, such as fast 160 ms or moderate 240 ms, and remains off the production path until the inventory is extended. Reduced motion must reach the same target immediately.

At the group boundary, switch tiers in one state update. Show both children at their final positions and breadcrumb `S17 > Service access (2 members)`. Focus remains on the group item. A second Right Arrow enters the first child. Left Arrow returns to the group. Merge restores the parent discretely. Repeated plus or wheel input cancels any experimental camera interpolation and retargets from the last rendered transform. Escape stops at that transform without changing selection. A detail payload with a different digest leaves the current view in place and shows stale status with Retry. Partial membership can list known children with a partial status, without claiming completeness.

For the negative case, keep endpoint labels, coordinates, and counts identical but remove or contradict `contains(G, ...)`. The render must not call the nodes members of `G`, reuse the parent as a child, or show a containing breadcrumb. This separates semantic correspondence from matching endpoints. The positive control keeps one node ID and digest through resolution-only zoom. A deterministic browser replay should assert rendered IDs, breadcrumb, active descendant, exact Enter target, counts, and status. Replaying under reduced motion must preserve them. This can falsify identity and focus behavior. It cannot show that people reacquire targets faster. No user study or browser replay was run. [zoom-05.md](zoom-05.md) concerns data refinement; this note concerns view handoff.

## Pattern pass

P10 and P38 require the missing-relation case. P19 keeps aggregate and node claims at their own granularity. P04 and P09 apply if verified, partial, stale, and unavailable states are added. P05 and P08 keep motion separate from authority and valid time. P13 favors reuse of the current transform path. For semantic tier transitions in this reader, the membership artifact, producer, bridge, breadcrumb surface, and semantic test remain unestablished: `artifact_missing`, `producer_missing`, `bridge_missing`, `surface_missing`, and `semantic_test_missing`. This is a research proposal, not an implementation or authority claim.
