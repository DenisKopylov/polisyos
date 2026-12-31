# Size and Color Checks for a Shared Bar Chart

Two choices are to add size-aware color or minimum mark rules now, or retain the current mapping and measure actual marks first. Choose the second. The research predicts a mark-size effect, but this checkout has no production consumer or local failure.

## Confirmed path and scope

`policy-engine/apps/runtime-dashboard/src/shared/charts/BarChart.tsx::BarChart` is exported from the shared charts index. It filters nonfinite values, draws one Recharts `Bar` with `maxBarSize={48}`, and assigns `Cell` fills from `chartTheme.success` or `chartTheme.alert` when `colorByValue` is enabled. The numeric value changes bar length. Category spacing determines thickness. The wrapper does not accept a data-driven size channel. Pointer hover opens a tooltip. Its named figure also includes an image label and a screen-reader table.

The component test mounts it through `RunComparisonVisual`. That component computes `target - base`, sets `colorByValue`, and titles the plot “Delta overview.” Its existing test checks the chart name and table values. It does not assert bar geometry or fill. `RunComparisonVisual` has no production import in the dashboard source. `RunComparePage` renders `PolicyDiffView` directly. The dashboard status chart also uses Recharts directly. For the inspected branch the state is `implemented_but_not_orchestrated`. Public admission and publication evidence is absent or unallocated on this path. The component has no issuer, signed artifact, or publish action.

## Evidence and limits

I read Szafir’s paper sections 6.1–6.2.2 in a course-hosted full-text PDF copy and checked the author lab’s bar data tables. The bar study retained 288 U.S. Mechanical Turk participants after exclusions. It used vertical bars among gray distractors, with tested thicknesses from 6 to 50 pixels and lengths from 3 to 150 pixels. Both thickness and length affected reported color differences. Longer marks gained discriminability until the response flattened near a two-to-one length-to-thickness ratio. A later analysis found no significant effect of total area. The paper says its size model is least reliable for very short bars. These findings motivate checking the rendered edges. They do not calibrate PolicyOS’s success and alert tokens or establish public-reader performance. ([Szafir, IEEE TVCG 2018](https://doi.org/10.1109/TVCG.2017.2744359), [author lab supplemental bar data](https://cmci.colorado.edu/visualab/VisColors/))

In the installed `recharts@2.15.4`, `Bar.getComposedData` maps the numeric value to bar height and category position size to width, then merges `Cell` properties. `renderRectanglesWithAnimation` interpolates width and height on changed data. The current official API explains explicit `barSize`, `maxBarSize`, and `minPointSize`. Its min-height example shows how a floor makes small marks visible, which can alter numeric geometry. I read the installed 2.15.4 implementation directly. The online documentation is current and may describe newer releases. ([Recharts Bar API](https://recharts.github.io/en-US/api/Bar/), [bar alignment guide](https://recharts.github.io/en-US/guide/barAlignment/), [bar minimum-size example](https://recharts.github.io/en-US/examples/BarChartWithMinHeight/))

WCAG 2.2 SC 1.4.11 evaluates essential graphics against adjacent colors. Passing that contrast check does not establish how well a reader distinguishes two sign colors. Thin marks can also appear fainter after antialiasing. ([W3C, Non-text Contrast](https://www.w3.org/WAI/WCAG22/Understanding/non-text-contrast/))

## Proposed fixture

Mount the shared `BarChart` test fixture with `colorByValue` and these exact labels and values:

- `Size reference +4` with target `4`
- `Double length +8` with target `8`
- `Mirror −4` with target `-4`
- `Measured zero` with value `0`
- `Unavailable delta` with value `NaN`

At a fixed 320-pixel chart width and 220-pixel height, record each rectangle’s width, height, and computed fill in light and dark themes. Repeat with seven `Density 01` through `Density 07` rows, each value `1`, to create a denser layout. The finite bars should have equal thickness within each layout. `Double length +8` should measure twice the length of `Size reference +4`. `Mirror −4` should match the absolute length of `Size reference +4`. The two positive bars should share the success token and the negative bar the alert token.

The measured zero stays in the chart data but has no visible length with Recharts’ default zero minimum. Its table cell remains `0.000`. `NaN` is filtered from plotted data, and the matching blank table cell resolves to `Unavailable`. These value-state controls ensure a missing mark cannot stand in for a measured zero. They do not change the size-by-color question.

Reverse row order as a negative control. Each finite label should keep the same size and sign fill while only its horizontal position and table order move. Compare the computed token pair at each observed geometry with Szafir’s size model as a research preflight. Poor predicted separation at both widths suggests the palette as the rival mechanism. A decline only in the dense layout suggests geometry. This does not prove perception. The equal positive and negative bars point in opposite directions, so the fixture cannot isolate color for a human sign-identification task. No rendering test or human study was run.

## Recommendation and pattern pass

Keep proportional lengths and existing fills if the wrapper is retained. Do not add a minimum size or adaptive palette until the real consumer shows a problem. A minimum can exaggerate a value. A size-dependent fill can change the sign cue when the underlying sign remains fixed. The visible heading, hover behavior, and reported table values must stay fixed through the geometry check. Recharts animates changed bars by default in this installed build, and the wrapper has no explicit reduced-motion input. Measure settled frames and treat any transition accommodation as a separate decision.

P03 and P05 keep publication scope and authority separate from chart paint. P10 and P38 require evidence about the size-by-color property rather than a token-presence check. P33 calls for the dense variant as a near-case. P13 and P27 favor settling the existing owner and consumer before another chart API. The proposed fixture remains `semantic_test_missing`. The recommendation is falsified if a routed consumer already checks the real rendered dimensions and theme fills across both densities and supplies a valid bound on the publication audience. The current test does neither.
