# Edge Atlas 05 — Treat geometric crossings as route candidates

Candidate research.

## Decision

**Policy question.** Which access project would bring more residents within a 20-minute wheelchair route of a clinic? The 20-minute count and gravity score are separate. The comparison needs traversable connections and mode-specific costs. Coordinate coincidence or elevation labels alone cannot answer it.

## Confirmed local seam

`AccessibilityData` in `policy-engine/src/polisyos/foundry/methods/catalog/spatial/protocols.py:148-193` accepts origin and destination coordinates, opportunity mass, and an optional cost matrix. Its validator checks shape. `AccessibilityIndexEstimator.pure_step` in `policy-engine/src/polisyos/foundry/methods/catalog/spatial/analysis.py:640-674` uses the matrix or computes coordinate distance with `cdist`, then returns scores and summary statistics. It reads no route topology or connector evidence. `SpatialResult` has no per-pair path status or route trace. Its test checks score shape for a fixed matrix at `policy-engine/tests/unit/foundry/methods/catalog/spatial/test_methods.py:126-146`.

`NetworkData` has a generic weighted adjacency matrix and optional node IDs (`policy-engine/src/polisyos/foundry/methods/catalog/network/protocols.py:31-69`). It carries no typed geographic or connector semantics. `CausalTab.tsx::asCandidateCausalGraph` and `DirectedPathPreview` expose candidate directed causal reachability. As `horizons/reread-06.md` says, that query concerns a causal projection, not pedestrian connectivity.

For the inspected estimator path, mode and time-specific traversability is absent/unallocated. No typed route producer or reader appears in the path. This establishes no live routing failure elsewhere. P01/P02 identify the unconnected capability, P10 the need for a semantic probe, and P05 the authority boundary.

## Evidence and alternatives

Shapely's `snap` aligns geometry within a tolerance and warns that the resulting geometry can still be invalid. It helps propose a contact. A route still needs graph incidence. [Shapely 2.2 snap reference](https://shapely.readthedocs.io/en/stable/reference/shapely.snap.html)

OpenStreetMap describes shared nodes as usually implying physical connection for routers. Ways crossing at different heights without connecting should keep distinct nodes. `layer` records relative vertical order at a crossing, not absolute elevation. Indoor `level` describes floors, and an element recorded across floors need not be accessible from each. [OSM Node](https://wiki.openstreetmap.org/wiki/Node) · [OSM layer](https://wiki.openstreetmap.org/wiki/Key%3Alayer) · [OSM levels](https://wiki.openstreetmap.org/wiki/Levels)

A lift has its own connector representation with level and wheelchair tags. Wheelchair access has no default value, so an absent value leaves access unknown. [OSM elevator](https://wiki.openstreetmap.org/wiki/Tag%3Ahighway%3Delevator) · [OSM wheelchair](https://wiki.openstreetmap.org/wiki/Key%3Awheelchair)

OSMnx converts each way's ordered node IDs into consecutive graph edges. Its XML test loads a local OSM fixture and checks expected neighbor edges. It demonstrates incidence construction, not grade separation or data completeness. [OSMnx `_convert_path`](https://github.com/gboeing/osmnx/blob/main/osmnx/graph.py#L3216-L3253) · [OSMnx XML test](https://github.com/gboeing/osmnx/blob/main/tests/test_osmnx.py#L2727-L2775)

A geometric rule can snap nearby lines and infer access from level or elevation numbers. It cheaply proposes joins, yet may connect a bridge to a path below or miss a ramp. The competing approach uses explicit walkable node incidence and ramp or lift edges with endpoints, mode access, source identity, and cost. A shortest-path algorithm follows graph edges and sums weights. NetworkX treats a missing named edge weight as 1, so incomplete costs need an explicit unknown state before routing. [NetworkX shortest paths](https://networkx.org/documentation/stable/reference/algorithms/shortest_paths.html)

Prefer explicit incidence as a small producer for the existing `travel_cost_matrix` seam. Keep snapping as a review suggestion with bounded tolerance. Numeric elevation changes alone should not change route status.

## Bounded result and review surface

A typed origin-destination result should bind graph edition, route mode, time scope, edge references, per-edge and total costs, status, and source freshness.

| State | Path and cost | Interpretation |
| --- | --- | --- |
| Known connected | Ordered path such as `origin → walkway → lift → upper landing → clinic`, with cost in minutes | A 24-minute route is known over the 20-minute bound, not disconnected. |
| Known blocked | No permitted route in a complete graph for the named time and mode, with blocker evidence | Preserve unreachable and its reason. |
| Unknown | Missing or stale endpoint, level, access, connector, or graph coverage. No path or numeric cost. | Exclude the pair from a complete-population matrix score. A separately selected fully known subset may be scored with its own named IDs and denominator. |

Never encode unknown as infinity or silently drop its row during materialization. This conflates missing routes with blocks or changes population. The reviewer sees the bound and graph edition, then a map and keyboard-readable step table. “Inspect path” opens connector, source, levels, access evidence, and costs. Use distinct text labels for blocked and unknown. The transport or building authority owns the access statement. PolicyOS may sign only the scoped score and supporting evidence.

## Discriminator

Use one origin, 100 clinic opportunities, and decay 1. A bridge and street cross at the same XY with separate nodes and no connector. A snap assigns cost 2 and score 50. Explicit incidence yields no route. Add a verified wheelchair-usable ramp or lift with total cost 16 minutes. The score becomes 6.25 and the path names the connector. A stale lift stays unknown. A known 24-minute route stays over the bound. Infinity gives zero contribution, so the current score cannot distinguish a block from missing evidence.

The negative control changes only `ele` or `level` while holding nodes and edges fixed. Status and cost must stay fixed. A nearby disconnected line at the same coordinates must also leave them unchanged. Adding the actual connector must change path and cost. This experiment is unrun. Falsify the recommendation if an existing consumer already returns source-bound, mode-specific paths and three-way status, or if controlled incidence changes never affect the decision while independent route evidence confirms the same access result. The chain remains absent/unallocated until a typed producer, reader, and distinguishing replay exist.
