# A Route Guide for Long Run Projects

**Candidate research.** This private note proposes a route-location pattern and grants no authority.

## Decision

Extend the existing `RunBreadcrumbs` to show the active route leaf and consistent return links. Keep run ancestry in a separate history surface until a producer supplies typed parent and rerun relations. Two approaches are available. The first only relabels the current trail. The second adds the current page and a stable run link. I recommend the second because a reader arriving at a deep URL can see where they are and how to return using data the route already has.

## Confirmed path

`policy-engine/apps/runtime-dashboard/src/features/runs/components/RunBreadcrumbs.tsx::RunBreadcrumbs` at `RunBreadcrumbs.tsx:12–41` renders a nav labelled with `pages.runs.runLineage`: Runs, the supplied `runId`, an optional Decision Artifact link, and a primary issue code. They share one compact style. `RunDetailLayout.tsx:615` mounts it in the summary rail. `RunDeckPage.tsx:433` mounts it at the top of the deck. The route tree includes `/runs/:runId/report`, which has no breadcrumb caller. Detail tabs include Overview, Causal, Governance, Evidence, Workflow, Artifacts, Agents, and Debug. A deep link can arrive without app history, so the guide must stand on route state alone.

`useRunDetailSummary.ts:87–107` resolves current aliases and withholds a cached run identity while a changed alias refreshes. `RunBreadcrumbs` still receives the route `runId`, so a resolved identity needs a separately labelled context line. `runDetailsSchemaInner` has no project or display-name field. `policy-engine/src/polisyos/runtime/manifest/__init__.py::RunManifest.parent_run_id` exists for replay or resume, but the route does not receive typed branch-versus-rerun semantics. `RunChoreographyPanel` marks branch events within a run. That panel shows local execution history, not parent-run traversal.

## Transfer from Legible London

The Yellow Book combines a wider map, local finding, and selective landmarks. Transfer its progressive context by placing the immediate choice in a stable larger frame. TfL’s interchange standard uses north-up maps inside stations and heads-up maps outside. Here, heads-up means the final label matches the active route. A three-area evaluation reported changes in wayfinding ease and failed-information observations, while calling its mystery-shop sample small and illustrative. That supports a design hypothesis, not a dashboard effect claim. [TfL Legible London Yellow Book](https://tfl.gov.uk/cdn/static/cms/documents/ll-yellow-book.pdf) · [TfL Interchange Signs Standard, Issue 5 §3.17](https://content.tfl.gov.uk/tfl-interchange-signs-standard.pdf) · [TfL evaluation of new areas](https://tfl.gov.uk/cdn/static/cms/documents/legible-london-scheme-evaluation-new-areas-report.pdf)

## Proposed hierarchy and states

Show `Runs → [run ID] → [active route]`. Use existing local style tokens, a 12 px context trail, a 14 px semibold active leaf, and a monospace run ID. Link Runs to `/runs` and the run ID to that run’s Overview. The final item names Overview, the selected tab, Deck, or Report and carries `aria-current="page"`. Keep the exact Decision Artifact link in a labelled landmark row using its existing `buildArtifactHref` reference. Place the issue code in the diagnostic summary. This gives one useful nearby landmark without making artifact or issue labels look like route parents.

For a direct `/runs/R14/deck` load, show Runs, R14, Deck even in a fresh tab. If `control-run-alias` resolves to `core-attempt-2`, retain the alias in the address trail and show a separate `Current run` label with `core-attempt-2` after the fresh read succeeds. While resolving, show the selector and a resolving status. On error, keep the selector and an unavailable status. Use the ID when a project or run name is absent.

If ancestry is needed, add a distinct Run history control fed by an explicit relation with relation type, source, and currentness. At this surface, run ancestry is `surface_missing`. The manifest’s optional parent ID does not establish separate branch and rerun semantics, so producer and bridge status remain unresolved. The breadcrumb communicates route location and carries no admissibility or publication authority. The artifact landmark remains evidence navigation.

## Accessibility and discriminator

Render the guide as `<nav aria-label="Breadcrumb"><ol>…</ol></nav>`, with ancestor links and a current-page leaf. The WAI-ARIA pattern defines breadcrumbs as ordered parent-page links. Hide separators from assistive technology. Keep links underlined and focus visible. Tab reaches the two ancestor links in order, Enter activates the chosen link, and the current leaf is not a tab stop. At 320 CSS px and 200% text zoom, wrap the full ID and labels without clipping or ellipsis. Do not use color alone. Keep the layout static for reduced-motion users. [WAI-ARIA APG Breadcrumb Pattern](https://www.w3.org/WAI/ARIA/apg/patterns/breadcrumb/) · [WCAG 2.2](https://www.w3.org/TR/WCAG22/)

**Unrun synthetic and accessibility check.** The ready deck setup is `RunDeckReportTimeSemantics.integration.test.tsx::verifyMountedEpoch("deck")`. It uses `runPaperPacketFixture`, `runPaperBasisBindingFixture`, and `runDetailsFixture`; after the detail source resolves as `core_run`, it mounts `run-deck-root` and its breadcrumb. Build an 18-run synthetic history with two children after R12 and a rerun from R13b to R14. Direct-load `/runs/R14/deck` with no browser history. Assert the route shows R14 and Deck, keyboard activation opens the intended parents, the current leaf is not focusable, and the full trail reflows at 320 CSS px and 200% text. With a typed relation, Run history may show R13b as the parent. Negative control. Remove that relation while holding run ID and route fixed. The breadcrumb stays identical and Run history reports unavailable. Falsify the proposal if the leaf cannot be derived from the direct URL or removing the relation changes an ancestry claim. No participant study, test, build, or browser run was performed.

**Pattern pass.** P03 favors a visible route projection. P05 keeps navigation outside authority. P10 requires task-level semantic checks. P13 favors extending one component. P38’s divergent case is a route selector resolving to a different current run. No end-to-end ancestry capability is claimed.
