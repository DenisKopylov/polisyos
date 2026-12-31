# Keep long comparison names readable before tuning their width

Candidate for the authenticated Runs comparison only. No font asset or authority is admitted.

## Decision

Keep the widget. Compare Manrope names, wrapped IBM Plex Mono for exact ID fallbacks, and Roboto Flex at 96% width. Treat wrapping as the baseline and require full text in every variant. Keep the width trial only if it reduces line breaks without making similar identifiers harder to distinguish.

`delta.label` comes from B, then A, then `metric_id`. The widget shows this single prop and uses `metric_id` only as the row key. Style it as an exact ID only when `delta.label === delta.metric_id`; exposing a separate key is outside this trial.

## Confirmed path

`policy-engine/apps/runtime-dashboard/src/features/runs/compare/PolicyDiffView.tsx:217` places the widget among the Runs comparison panels. `policy-engine/apps/runtime-dashboard/src/features/runs/compare/delta-widgets/IdentifiabilityTrajectory.tsx:23-39` renders up to six `DeltaQuantity` rows. The first pill reads A identifiability. The second shows `delta.label` and B identifiability. `IdentifiabilityPill` at `policy-engine/apps/runtime-dashboard/src/features/runs/compare/delta-widgets/IdentifiabilityTrajectory.tsx:47-60` applies `text-sm`, truncates its label, and prints `unknown` for null or absent values. `metric_id` supplies the React key at line 26. The text can be visually ellipsized without a row-level reveal action.

`policy-engine/src/polisyos/runtime/http/services/compare.py:54-99` pairs only metric IDs present on both runs, omitting a row when absent on either side. `_delta_for_metric` at lines 250-301 chooses `b.label or a.label or metric_id`. `policy-engine/apps/runtime-dashboard/src/api/validators.ts:6934-6952` makes `uncertainty` nullable or optional while an existing uncertainty object requires an identifiability enum. The pill prints the same word, `unknown`, when the B uncertainty object is absent and when it explicitly reports `identifiability: "unknown"`. Width tuning cannot distinguish those evidence states.

`policy-engine/apps/runtime-dashboard/src/styles.css:15-16` defines IBM Plex Mono and Manrope, loaded in `policy-engine/apps/runtime-dashboard/src/main.tsx:3-9`; the visible label inherits Manrope. `policy-engine/docs/brand/TYPOGRAPHY_UA_RU.md` assigns Plex Mono to IDs and Manrope to UI. `interactions/visual-01.md` and `horizons/coherence-03.md` cover typography roles and reading hierarchy. The broader `followup.md` and `synthesis.md` were checked for overlap. This note isolates long comparison-name discrimination. Live density CSS sets roots to 16, 15, and 14px even though `policy-engine/docs/brand/COMPOSITION_RULES.md` says density scales spacing rather than typography, so inspect all modes.

## Evidence and candidate

The Google Fonts metadata for [Roboto Flex](https://github.com/google/fonts/blob/main/ofl/robotoflex/METADATA.pb) lists Latin and extended Cyrillic coverage, `wdth` from 25 to 151, and `opsz` from 8 to 144. Font metadata does not prove legibility here. OpenType defines normal width as 100 and says text width depends on the content string, so automated adjustment needs refinement against real examples ([registered `wdth` axis](https://learn.microsoft.com/en-us/typography/opentype/otspec182/dvaraxistag_wdth)). CSS Fonts maps the high-level width property to `wdth`, prefers high-level properties over raw variation settings, and lets optical sizing follow the used text size ([CSS Fonts Level 4](https://www.w3.org/TR/css-fonts-4/)).

At the comfortable 16px root, `text-sm` is 14px. Trial `font-stretch: 96%`, `font-weight: 400`, `line-height: 1.5`, and `font-optical-sizing: auto`. `opsz 10.5pt` is the nominal conversion for 14 CSS px, not a guaranteed browser selection because optical sizing may use other signals. Compare 96% and 100% Roboto Flex against current Manrope and wrapped Plex Mono. If Roboto Flex is unavailable, use Plex Mono with wrapping for exact IDs. Keep the full string in normal document text and let a pill reserve about two lines with `min-height: 2.8em`; allow taller rows when a name needs more lines.

## Distinguishing experiment

Use a synthetic pair whose visible names differ only in the last digit, such as `public_funding.coverage_2025` and `public_funding.coverage_2026`. Target a specimen near 255px at the normal 100% instance and a 248px usable pill width. The proportional estimate at 96% is about 245px, near a one-line fit. Measure the actual string in the browser because glyph shaping varies by content. Keep every variant untruncated and check the final digit, `0/O`, `1/l`, underscore, period, and hyphen recognition. Use a short `policy_cost` label as a negative control and require unchanged visual weight and wording.

For mixed evidence, keep both metric sides present. Set A identifiability to `estimated` and omit B's uncertainty object. Check that `estimated` and `unknown` remain legible. A second fixture with a present B uncertainty object whose enum is `unknown` should produce the same current text; record this as an existing semantic merge. Removing the metric from one run should remove the whole row under the producer path, not create a side-null width case.

The row is static, so the trial adds no keyboard stop, tooltip, action, or motion. At 320 CSS pixels and 400% zoom, verify single-direction reflow and no clipped identifier. Override line height to 1.5, letter spacing to 0.12em, and word spacing to 0.16em. WCAG explains reflow and spacing adaptation, and permits ellipses only while the content stays available ([Reflow](https://www.w3.org/WAI/WCAG22/Understanding/reflow.html), [Text Spacing](https://www.w3.org/WAI/WCAG22/Understanding/text-spacing.html)). Keep the same explicit status words in light, dark, and unavailable-font states. Falsify the width treatment if it fails to reduce wrapping near the 255px/248px boundary, makes the final digit or confusable glyphs harder to distinguish, or changes the short control or status wording. This browser fixture and visual review remain unrun. No user study is proposed.

## Pattern pass

P04 records the visible merge of absent uncertainty and explicit unknown. P05 keeps typography inside presentation authority. P10 requires a task-level discrimination check rather than a line-count proxy. P13 keeps the experiment local to the existing widget. P38 asks whether a shorter string actually improves identity recognition. The variable-width treatment remains `verification_missing` until that experiment is run.
