# Review causal correspondences before testing the target

*Candidate research.*

## Decision and current path

Add one `Review correspondence` action in the target Case Workspace. Reviewers can confirm, break, or reassign source-to-target roles or directed edges, then request a target-only check. The source proposes what to test. Target evidence controls candidate survival.

`CaseWorkspacePage.tsx::AuthorizedCaseWorkspace` (`policy-engine/apps/runtime-dashboard/src/features/runs/routes/CaseWorkspacePage.tsx:1016`) binds a packet to its run and shows epoch, artifact, acquisition, and human-decision context. `CompareGraphsPanel.tsx::computeGraphDiff` (`policy-engine/apps/runtime-dashboard/src/features/causal/components/CompareGraphsPanel.tsx:126`) matches only identical IDs and offers side-by-side, overlay, or diff. `CausalTab.tsx::asCandidateCausalGraph` (`policy-engine/apps/runtime-dashboard/src/features/runs/routes/tabs/CausalTab.tsx:163`) filters nonunique IDs, strips estimates and methods, and marks retained edges unidentified. `CandidateCausalReportSummary` (`CausalTab.tsx:779`) reads an existing target report as `descriptive_candidate_only` with currentness `not_established`; it does not initiate a test. `RunNarrativeView` (`RunNarrativeView.tsx:129`) and `AtlasRunDeck` (`AtlasRunDeck.tsx:199`) are readouts. The proposed capability has `artifact_missing` for a mapping receipt, `bridge_missing` to a target producer, `surface_missing`, and `semantic_test_missing`.

## Case and evidence

Use London’s central charge as the source case and New York’s Congestion Relief Zone as the target. TfL’s April 2005 report describes a £5 weekday charge in a 22 km² zone from 07:00 to 18:30, with a 90 percent resident discount. It reports 2004 entry traffic 18 percent below 2002 and excess delays about 30 percent lower than before charging. These are London-specific measures and periods. ([TfL, *Congestion Charging: Third Annual Monitoring Report*, §§1.2–3](https://tfl.gov.uk/cdn/static/cms/documents/central-london-congestion-charging-impacts-monitoring-third-annual-report.pdf#page=12))

The MTA defines a different zone south of and including 60th Street, with roads excluded. Toll rules vary by vehicle and time, with credits, discounts, and exemptions. ([MTA, *A New Congestion Relief Zone for New York*](https://www.mta.info/document/131571#page=1)) Its April 28, 2025 report gives March daily average CRZ entries of 496,009, about 3 percent above February with seasonal traffic. CBD entries including excluded roads were 13 percent below the historical March average. Those comparisons do not transfer TfL’s 18 percent. ([MTA Bridges and Tunnels Committee, April 28, 2025, p. 46](https://www.mta.info/document/170871#page=47))

| Correspondence under review | Action |
| --- | --- |
| TfL operator → MTA program | Map the operational role only. Leave legal mandate unmatched. |
| London zone → CRZ | Review the exact target boundary and exclusions. |
| London resident discount → NYC low-income discount or crossing credit | Break the match because eligibility and terms differ. |
| Charge → entries → target toll → CRZ entries | Propose a structural hypothesis. Do not carry the source estimate. |

Markman and Gentner’s one-shot mapping experiments found that structural comparison can shift choices toward relational roles despite tempting visual resemblance. Their picture task does not validate policy experts. ([“Structural Alignment during Similarity Comparisons,” *Cognitive Psychology* 25, 1993](https://groups.psych.northwestern.edu/gentner/newpdfpapers/MarkmanGentner93c.pdf#page=1)) Gentner and Markman treat projected inferences as guesses requiring factual checks. ([“Structure Mapping in Analogy and Similarity,” *American Psychologist* 52(1), 1997](https://www.qrg.northwestern.edu/papers/Files/Gentner_Markman_AmPsy_Jan97.pdf#page=5)) Correll and Gleicher’s crowdsourced experiments found uncertainty encodings changed decisions. Keep each city’s scope, period, and comparison in text. ([“Error Bars Considered Harmful,” *IEEE TVCG* 20(12), 2014](https://doi.org/10.1109/TVCG.2014.2346298))

## Proposed storyboard and discriminator

1. Open one exact target run. Show ID, boundary, data period, source and receipt times, and freshness. Attach London as comparison context.
2. Select one row in a textual correspondence list beside static graphs. Offer `Map to target`, `No counterpart`, `Break mapping`, and `Mark unresolved`. Show definitions and reason. Same words or IDs never accept a match. Keep legal mandate and discount unmatched or broken.
3. Press `Preview target-only check` after selecting target evidence. The producer receives target graph, evidence, scope, rule, and proposed target relation. Exclude source estimates, charge amounts, authority, and recommendations. Missing or stale target evidence yields unavailable or historical output.
4. Read a receipt binding both artifact identities, mapping edits, test reference, target time scope, rule version, and candidate status. Saving changes review context only. It cannot promote a design or publish a recommendation.

On this MTA snapshot, a limited descriptive candidate survives: CBD entries were below the historical March average while CRZ entries rose from February with seasonality. This does not independently establish a causal toll effect. `Fewer entries → improved bus reliability` remains `not_established` until the target case has a matching outcome. Stale target input leaves the old receipt historical and requires new evidence for refresh.

A passive graph diff or deck is cheaper but cannot record a broken match or run the target check. The row action is the smallest extension of the exact Case Workspace binding and CausalTab report reader. Replay with synthetic artifacts and real keyboard actions: open a fixed target packet, attach London, map the operator and entry edge, break the discount, then request the check. Change only the source outcome in a synthetic twin while target inputs stay fixed. The target result should stay the same, though its source reference may change. Remove the target evidence reference and the check must become unavailable. Change the target baseline or period and the result must change or become limited. Check row focus, one textual screen-reader result, and identical state with `prefers-reduced-motion`. WCAG 2.2 requires keyboard operation and visible focus and allows disabling interaction-triggered motion. ([W3C, *WCAG 2.2*, SC 2.1.1, 2.4.7, 2.3.3](https://www.w3.org/TR/WCAG22/)) No replay was run and no people were tested.

P02, P03, P04, P05, P07, P08, P10, and P38 apply. A visual match that passes after its role or direction changes is a P38 proxy failure. Practical consequence: reuse the target case and report reader, then add a reversible receipt and target-only bridge only if a producer can consume it. A source estimate changing the target result would disconfirm the design.
