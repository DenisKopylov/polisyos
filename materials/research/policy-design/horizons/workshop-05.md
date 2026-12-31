# Start candidate identification from whichever trait is already known

## Decision

Should Evidence Fabric retain one metric-led source-discovery request, or let a reviewer narrow candidates incrementally from any known facet? Keep the existing request and actions. Add Xper-style facet comparison only if the selected discovery candidate can carry its source identity and match evidence into the existing Resolve or Preview path. A facet that cannot change an eligible next action should not be suggested. Every result stays a source candidate, with no policy authority.

## Xper3 finding

Xper3 permits interactive identification from any diagnostic descriptor, with successive candidate reduction. A published Central European key covers 27 Pteromalus albipennis group species and 18 similar species, using qualitative traits and measurements to distinguish lookalikes including P. capito, P. albipennis, and P. cingulipes. [Klimmek and Baur, “An interactive key to Central European species of the Pteromalus albipennis species group…”](https://doi.org/10.3897/BDJ.6.e27722)

Table 3 in the Xper3 guide lists five items. A and D have red wing colour, B has red and blue, and C and E have blue. Red leaves {A, B, D}. Antennae are A unknown, B and D elongated, and C and E clubs, so elongated leaves the same set. B’s set-valued colour still intersects red. Surface scales and cerci count do not split the candidates. The published table has no empty antenna cell. In a proposed copy, set D’s antenna to empty; red then elongated leaves {A, B}. Change A from unknown to empty as a negative control, leaving {B}. [Kerner et al., “An Xper3 reference guide for taxonomists”](https://doi.org/10.5852/ejt.2025.987.2875)

Keep user skip, stored unknown, empty description, set-valued variation, and inapplicability distinct. Skip adds no filter. Unknown remains compatible with any state; empty supports none; set-valued description matches by intersection; inapplicability follows a parent-state rule. Xper2’s FAQ tells users who do not know a specimen state to select all plausible states, a workflow distinct from Xper3’s stored unknown cell. [Xper2 usage FAQ](https://infosyslab.fr/resources/software/xper2-2/faq_use/)

Mkey+ documentation lists operations for loading descriptive data and returning or recomputing remaining items and discarded descriptors. This is API documentation, not a verified implementation trace. Xper3 is not open source, and I did not inspect the API repository. [Xper3 Mkey+ REST documentation](https://xper3.fr/wp-content/uploads/2024/10/Mkey.pdf)

## Closest PolicyOS path

`EvidenceFabricPage` mounts `DataIntelligencePanel`. `currentNeed` includes metric, geography, time bounds, granularity, quality threshold, and purpose. `handleDiscover` sends it through `useDiscoverDataSources` to `POST /api/v1/control/data/discover`, then the route and lifecycle service reach `RetrievalService.discover` and `ExploreLaneDiscovery`.

In `ExploreLaneDiscovery._descriptor_match_score`, score tokens come from `need.metric` and are matched against dataset ID, name, description, and tags. Geography, time, granularity, and quality do not affect that score. The panel lists each candidate with its confidence. Resolve sends `currentNeed` separately; Preview takes a `FetchPlan`. The discovery row has no candidate-to-action binding, so the path has `bridge_missing` and `surface_missing` for field-level reasons. A test in `DataIntelligencePanel.test.tsx` checks valid budget dispatch and rejects invalid budgets. It was not run.

Keep metric-led discovery, or add incremental facets over DataNeed and current candidates. Favor facets only when producer-bound reasons and the selected candidate ID reach Resolve or Preview and change eligibility or the request. Otherwise keep the current panel.

## Proposed interaction and distinguishing experiment

Let reviewers apply any supported facet, skip, undo the last filter, and inspect “Why excluded?” for removed candidates. Display explicit match, set overlap, unresolved or stale metadata, inapplicability, and explicit mismatch as text. Missing metadata and budget truncation stay unresolved. Show “not returned” separately from exclusion, and require source-defined evidence for absence. Undo restores the candidate set and query. Use keyboard-operable controls, accessible reasons, and announced count updates. No animation is required.

For an offline synthetic fixture, copy Table 3, set D’s antenna cell empty, and add F with explicit source-defined state “absent.” Red then elongated leaves {A, B}; D and F are excluded. Querying absent retains F. A skip adds no filter. These are proposed, unrun edits. For PolicyOS, use four metric-matching datasets with North, South, North and Central, or unknown geography. North retains the first, multivalued, and unknown candidates, and excludes South. Skip preserves all four. Remove South’s geography as a negative control; it moves from excluded to unresolved. Bind a retained candidate ID and evidence version into Resolve or Preview and inspect the request. Suggest a next facet only if it changes an eligible action. Falsify the extension if existing code already supplies field reasons and exact candidate binding, or if metadata removal does not change explanation and eligibility. These experiments were not run.

## Pattern pass

P01, P02, P03, P04, P05, P10, P12, and P13 apply. Typed discovery exists, while this panel path lacks candidate binding (`bridge_missing`) and field explanations (`surface_missing`). Lexical confidence grants no authority. Reuse current contracts, carry versioned match evidence, and stop if no eligible action changes. Prior synthesis and follow-up cover decision value and unresolved evidence. Earlier discriminator and exploration notes have no Xper or Mkey case.
