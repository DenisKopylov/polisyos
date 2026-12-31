# Bind paired scroll to a unique metric row

**Decision.** In one returned comparison frame, should `PolicyDiffLayout` sync by scroll fraction or by paired metric row? Test `metric_id` correspondence inside the existing synced mode. Keep the current ratio as control, retain independent scrolling, and make explicit seek to the selected or next metric a lower-cost rival. This is presentation state and grants no policy authority.

## Confirmed path

`PolicyDiffLayout::syncPeer` owns the behavior in `apps/runtime-dashboard/src/features/runs/compare/PolicyDiffLayout.tsx`. Its left and right `div`s are independent `overflow-auto` containers, each capped at 720px. It maps `source.scrollTop / (source.scrollHeight - source.clientHeight)` to the same peer fraction. The toggle exposes `aria-pressed` and turns sync off.

`PolicyDiffView` sends the same ordered `deltas` to both `RunComparePane`s and `CausalDeltaStrip`. `toDisplayDeltas` preserves API order and maps side values independently. Each pane row keys on side plus `metric_id`; a null-side value leaves the row present with unavailable text. The active value card and wrapped `.point` text can still shift row positions. The current test checks only 250/500 mapping to 500/1000. It has no metric rows. `toDisplayDeltas` does not reject duplicate IDs, and the DOM exposes no row ID. Earlier horizon notes cover aligned quantity rows, panel reflow, changed baselines, and motion, but do not measure same-frame row correspondence after text expansion.

## Evidence and options

The CSS Scroll Anchoring working draft selects a DOM node per scrolling box and adjusts that scroller when the node moves. Such adjustments generate scroll events, which `syncPeer` processes like any other event. Native anchoring preserves a local node position. It does not choose a paired PolicyOS metric. The exact engine effect here is unobserved. [CSS Scroll Anchoring Module Level 1, sections 2 and 2.2](https://www.w3.org/TR/css-scroll-anchoring/)

React says list keys identify siblings through insertion and reorder and must be unique among siblings. Keys are not DOM attributes, so application mapping needs an explicit row identity or ref map keyed by `metric_id`. [React, Rendering Lists](https://react.dev/learn/rendering-lists)

Diff2Html's `SideBySideRenderer.processChangedLines` emits pairs up to the longer side and leaves an empty slot where one side has no line. Its README shows the side-by-side output. This is layout prior art; text matching alone cannot establish semantic policy correspondence. [Diff2Html renderer](https://github.com/rtfpessoa/diff2html/blob/master/src/side-by-side-renderer.ts#L1307-L1453) · [example](https://github.com/rtfpessoa/diff2html/blob/master/README.md#diff2html-usage)

WCAG's meaningful-sequence guidance supports a programmatic reading order that preserves meaning. Its keyboard criterion requires comparable keyboard operation. Keep A, rail, and B in DOM order, retain native rail buttons and `aria-current`, and keep focus on the initiating seek control. [WCAG 2.2 SC 1.3.2](https://www.w3.org/WAI/WCAG22/Understanding/meaningful-sequence) · [WCAG 2.2 SC 2.1.1](https://www.w3.org/WAI/WCAG22/Understanding/keyboard)

## Proposal and discriminator

Compare proportional sync, application correspondence, and explicit unlocked seek. Application correspondence finds the topmost visible metric row, preserves the fraction scrolled within that row, and maps to its unique `metric_id` in the peer. CSS native anchoring handles local layout changes. CSS placement handles pane and rail geometry.

Use six sections and a 360px viewport. Both panes have a 120px lead-in. A has six 160px sections, for 1,080px content and 720px maximum scroll. In B, text expansion makes M2 460px, for 1,380px content and 1,020px maximum. At A `scrollTop = 440`, M3 starts at the top. Proportional sync computes `440/720 = 0.6111` and places B near 623px. B's M3 starts at 740px, so 117px of M2 remains above it. Identity mapping places B at 740px. This is a constructed geometric mismatch, not a measured user error.

The no-effect control gives both panes the same six 160px rows. At `scrollTop = 440`, both methods land at M3's 440px start. The mapper must leave the scroll and announcement unchanged. Repeat with B's M2 value null, which still has a valid row. Then supply a duplicate M3 ID and a unique source ID with no target row. Refuse ambiguous or unmapped matches, leave the peer where it is, and announce a short status. Never pick the first duplicate or nearest label.

The simpler rival adds explicit `Jump to metric` and `Next metric` actions to the existing rail. They scroll both panes only on user request. This avoids continuous coupling. Keep focus on the rail button and announce the target once. If pane scrolling is offered to keyboard users, label each scroll region from its run heading and make it focusable. Keep jumps instantaneous under the dashboard motion inventory.

Measure the share of scroll events with the same unique top `metric_id`, paired section-start offset as a fraction of viewport height, ambiguous/unmapped rate, and input latency. A mounted-route test should insert height above the visible row to check the UA-scroll-event path. Prefer identity sync only if it fixes the expansion case, preserves the control within 1 CSS px, and does not harm seek, keyboard, or screen-reader use. Keep explicit seek alone if continuous mapping adds no observed task value or ambiguous anchors occur on valid payloads. No browser or human experiment was run.

**Pattern pass.** P10 applies because the current test proves ratio arithmetic, not paired-row meaning. P13 favors reusing the rail and toggle before a synchronization subsystem. P38 asks whether fraction is an adequate proxy for same-metric viewport correspondence. The mapper is `semantic_test_missing` until the expansion, null, duplicate, unmapped, no-effect, and accessibility cases pass. Current ratio sync is verified only for proportional geometry.
