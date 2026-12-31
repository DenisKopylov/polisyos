# Align route icons and semantic radicals on one optical grid

*Candidate research — visual interaction, case 05.*

## Decision

Share an optical slot system across route/action icons and semantic radicals while keeping meaning
types separate. In the command palette, consume each surface’s existing `surface.glyph`. Keep
Lucide icons for direct verbs and the current ten-radical grammar. If `resolveGlyphForTerm` has no entry,
show the term text without guessing a semantic radical.

## Source-bound route case

`RouteIconProvider` manages the browser tab favicon. It classifies `/login`, `/public/decisions`,
and `/welcome` as public brand paths and updates the favicon in `syncFavicon`
(`policy-engine/apps/runtime-dashboard/src/app/providers/RouteIconProvider.tsx:15` (`resolveBrandSurface`), `policy-engine/apps/runtime-dashboard/src/app/providers/RouteIconProvider.tsx:24` (`resolveFaviconHref`), `policy-engine/apps/runtime-dashboard/src/app/providers/RouteIconProvider.tsx:46`
(`RouteIconProvider`)). `AppRouter` mounts it at the shell (`policy-engine/apps/runtime-dashboard/src/app/routes/routes.tsx:183`). It does not
provide in-page route icons. Those come from Lucide values in `AppMobileNav`, and
`MobileNav` renders each 20px icon beside its visible label (`policy-engine/apps/runtime-dashboard/src/app/layout/AppMobileNav.tsx:16`
(`ANALYST_NAV`), `policy-engine/apps/runtime-dashboard/src/app/layout/AppMobileNav.tsx:43` (`CLERK_NAV`), `policy-engine/apps/runtime-dashboard/src/shared/ui/responsive/MobileNav.tsx:55` (`item rendering`),
`policy-engine/apps/runtime-dashboard/src/shared/ui/responsive/MobileNav.tsx:68` (`icon and label`)).

The surface registry already requires a typed `GlyphName` for each entry (`policy-engine/apps/runtime-dashboard/src/app/surfaces/surfaceRegistry.ts:52`
(`SurfaceRegistryEntry.glyph`)). For example, `runs.cycleBoard` carries `reproducibility` and resolves to
`/runs/cycle-board` (`policy-engine/apps/runtime-dashboard/src/app/surfaces/surfaceRegistry.ts:111` (`WORKSPACE_CHILD_SURFACES`), `policy-engine/apps/runtime-dashboard/src/app/surfaces/surfaceRegistry.ts:123` (`resolveHref`)), while
`runs.overview` carries `governance-pass` and resolves inside a run (`policy-engine/apps/runtime-dashboard/src/app/surfaces/surfaceRegistry.ts:130`
(`RUN_DETAIL_SURFACES`), `policy-engine/apps/runtime-dashboard/src/app/surfaces/surfaceRegistry.ts:141` (`resolveHref`)). `CommandPalette` ignores those glyphs.
Its separate partial `SURFACE_ICONS` map assigns `PanelTop` to `runs.overview`, then also
uses `PanelTop` as the fallback for unmapped entries such as `runs.cycleBoard`
(`policy-engine/apps/runtime-dashboard/src/features/commandPalette/CommandPalette.tsx:56` (`SURFACE_ICONS`), `policy-engine/apps/runtime-dashboard/src/features/commandPalette/CommandPalette.tsx:89` (`SurfaceCommandItem`)). The label is still
rendered, and selection navigates to `surface.href` (`policy-engine/apps/runtime-dashboard/src/features/commandPalette/CommandPalette.tsx:103` (`SurfaceCommandItem`),
`policy-engine/apps/runtime-dashboard/src/features/commandPalette/CommandPalette.tsx:320` (`navigate(surface.href)`)). This is a visual identity gap. Destination behavior remains
controlled by the registered href. The precise missing link is `surface_missing` in this palette
projection.

The editor already pairs semantic glyphs with words in its composer summary through `ProvenanceStrip`
(`policy-engine/apps/runtime-dashboard/src/features/composer/routes/LaunchRunPage.tsx:27` (`composerHeroProvenance`), `policy-engine/apps/runtime-dashboard/src/features/composer/routes/LaunchRunPage.tsx:328` (`ProvenanceStrip`)). In reading tools, action
icons have their own verbs. `TrustInspector` keeps `Copy audit link` beside the Copy icon and writes
a URL to the clipboard, while `Open deep dive` sits beside ExternalLink and opens a new tab
(`policy-engine/apps/runtime-dashboard/src/shared/ui/trust-view/TrustInspector.tsx:221` (`Copy audit link label`), `policy-engine/apps/runtime-dashboard/src/shared/ui/trust-view/TrustInspector.tsx:239` (`Open deep dive label`), `policy-engine/apps/runtime-dashboard/src/shared/ui/trust-view/TrustInspector.tsx:235`
(`window.open`), `policy-engine/apps/runtime-dashboard/src/shared/ui/trust-view/TrustInspector.tsx:269` (`clipboard write`)). These actions have different results,
and their text labels remain visible.

`Glyph` takes only the `GlyphName` union, whose ten members come from
`glyph-vocabulary.ts`; `resolveGlyphForTerm` returns `null` when no mapping exists (`policy-engine/apps/runtime-dashboard/src/shared/brand/Glyph.tsx:7`
(`GlyphSize`), `policy-engine/apps/runtime-dashboard/src/shared/brand/Glyph.tsx:118` (`Glyph`), `policy-engine/apps/runtime-dashboard/src/shared/brand/glyph-vocabulary.ts:15` (`GLYPH_NAMES`),
`policy-engine/apps/runtime-dashboard/src/shared/brand/glyph-vocabulary.ts:48` (`DOMAIN_VOCABULARY`), `policy-engine/apps/runtime-dashboard/src/shared/brand/glyph-vocabulary.ts:82` (`resolveGlyphForTerm`)). The brand
specification limits glyphs to visual grammar and reserves evidence and authority for typed owners
(`policy-engine/docs/brand/GLYPH_SPECIFICATION.md:14`). A radical can identify a concept. Typed evidence and permissions still own the
decision.

## Evidence and options

Wiedenbeck’s original interface study found the best first-session task performance with labels
alone or labels paired with icons. Icon-only users took longer and asked for more help. They
improved after practice, though their skill retention was worse across sessions ([Wiedenbeck, 1999](https://doi.org/10.1080/014492999119129)).
McDougall and Isherwood found semantic closeness between an icon and its function was the strongest
early predictor of identification, while familiarity mattered more after learning
([McDougall and Isherwood, 2009](https://doi.org/10.3758/BRM.41.2.325)). Neither study tests PolicyOS radicals or policy routes, so they support labels
and direct meaning rather than claiming recognition for this alphabet.

GOV.UK’s icon guidance puts icon use in a text-first system and describes icons as purposeful
anchors beside written content ([GOV.UK icon guidance](https://brand.design-system.service.gov.uk/icons/)). Carbon documents 16, 20, 24, and 32px size tiers
and pairs 16px and 20px icons with 14px and 16px text ([Carbon icon guidelines](https://www.carbondesignsystem.com/building-blocks/foundations/icons/guidelines)). Material Symbols exposes
weight, grade, and optical-size axes, with stroke weight adjusted as rendered size changes
([Material Symbols guide](https://developers.google.com/fonts/docs/material_symbols)). Lucide’s default stroke is 2px ([Lucide stroke-width guide](https://lucide.dev/guide/react/basics/stroke-width)), while PolicyOS radicals use
1.25px or 1.5px in a 24-unit viewBox (`policy-engine/apps/runtime-dashboard/src/shared/brand/Glyph.tsx:12` (`SIZE_STROKE`), `policy-engine/apps/runtime-dashboard/src/shared/brand/Glyph.tsx:156`
(`SVG rendering`)). A shared display slot does not guarantee matching visual weight.

One option is to complete the `SurfaceId` to Lucide map. That would remove generic fallbacks
while keeping familiar action shapes, but duplicates meaning already stored in `surface.glyph`.
Another option is to consume the existing semantic glyph on surface rows, keep Lucide for verbs like
copy and open, and align both families through shared size slots, optical stroke tuning, and the
current text alignment rules. Choose the second. The dashboard gets one placement rhythm without a
second semantic dictionary or a larger glyph alphabet. PolicyOS already aligns 14px glyphs to the
Manrope cap height. Apply that principle to the shared slot and tune stroke by rendered size
(`policy-engine/docs/brand/TYPOGRAPHY_UA_RU.md:160`).

Pattern pass: `P03` marks the missing projection, `P05` keeps authority with
typed owners, `P10` requires evidence of semantic adequacy, and `P13`
discourages duplicate registries. `P35` applies to term coverage. The denominator is
every key in the complete `DOMAIN_VOCABULARY` TypeScript object (`policy-engine/apps/runtime-dashboard/src/shared/brand/glyph-vocabulary.ts:48`, `policy-engine/apps/runtime-dashboard/src/shared/brand/glyph-vocabulary.ts:78`). A
source-only census of that complete object found 29 keys, matching ADR-045 (`policy-engine/docs/adr/ADR-045-glyph-alphabet-limit-10.md:15`). The
specification and source comment still say 18 (`policy-engine/docs/brand/GLYPH_SPECIFICATION.md:25`, `policy-engine/apps/runtime-dashboard/src/shared/brand/glyph-vocabulary.ts:5`). Reconcile these
sources before claiming full coverage.

## Evaluation and falsifier

Compare three versions of a synthetic command palette task: the current fallback, the existing
`surface.glyph`, and text alone. Ask people to open the cycle board or a run overview. Keep the
labels, hrefs, permissions, and available entries identical. Record correct destinations, selection
time, and any reading of a radical as an approval or status. The destination and permissions stay
fixed in every arm, and the study uses no live service or policy data. If semantic glyphs do not
improve correct first-use selection over text alone, or they suggest approval where none exists,
retain labels and omit the glyph for that route. No code or participant test was run for this note.
