# Keep capability search reachable without a global candidate count

## Decision

Should the authenticated header show “Capabilities: N” beside Search work? Remove the badge from persistent chrome while retaining Search and moving a scoped count with completeness into the open palette. The rival keeps the current header because a stable cue may help occasional users discover capability search.

## Confirmed path and boundary

`AppShell` mounts `Header` on authenticated workspace routes. For non-clerk users, `Header` requests a blank-query match-all capability discovery over six resource kinds, then renders `response.results.length` as a neutral badge. Search work is a separate button gated by `enableCommandPalette`. The count does not show the response frontier or whether the listed candidates are executable or authoritative.

The response contract carries `frontier.completeness_status`, `returned_count`, `actual_cutoff`, and incompleteness reasons. Each result separately carries discovery, execution, and authority posture. These fields make a two-item partial response materially different from a two-item complete response. The Header projects both as “2”. No live response was observed, so this is a source-level scope gap rather than a verified user-facing failure.

`CommandPalette` starts a separate nonblank query only while open and the flag is enabled. It binds results to the current request and shows each item’s three postures. It shows frontier completeness for empty results, then omits it when positive items exist. That partial-positive signal remains `surface_missing` until the palette exposes it beside results.

Keep the sidebar’s authorized text labels, the Search and Help controls, and the active-page indication. On narrow screens the sidebar is hidden and `AppMobileNav` supplies labeled bottom links with `aria-current="page"`. Keep `review-required` and `review-sample-unknown` states, health/live state, and any runtime incident unchanged. Those can change the reader’s next decision or available work. The raw global candidate count is only a discovery projection and does not grant authority.

## Evidence and limits

Tuch and colleagues studied 36 website start-page images with 48 undergraduate participants. Greater visual complexity tracked higher arousal and more negative ratings, slower visual search, and lower delayed recognition. The experiment supports measuring both felt load and reading outcomes, but its start pages do not test a small persistent badge during policy reasoning. [Website complexity experiment](https://www.sciencedirect.com/science/article/abs/pii/S107158190900055X)

Pirolli and Fu’s original SNIF-ACT paper compared a content-scent model against 91 link choices from four people completing two Web tasks. Higher-ranked link cues were chosen more often. It motivates keeping labeled actions and route names visible when trimming chrome. The small novice Web sample does not establish whether a capability count improves discovery in an authenticated expert workbench. [SNIF-ACT original study](https://www.peterpirolli.com/ewExternalFiles/Pirolli-Fu%20UM2003.pdf)

Hart and Staveland describe NASA-TLX as a task-specific workload estimate with mental effort and frustration among its dimensions. Use those ratings after a reasoning task, then add short exploratory items about attention displacement and control. The added items are not a validated interruption scale. [NASA-TLX development study](https://www.nasa.gov/wp-content/uploads/2026/01/hart-staveland-original-1.pdf#page=8)

## Distinguishing replay

Compare three shells with the same route, task content, labels, action permissions, and statuses. Arm A keeps the count in its current position. Arm B moves it to the end of the same header row while keeping every cue visible. Arm C removes only the persistent count; Search work still opens the same palette. The ordering arm separates reduced competition from rearrangement. In C, show the result count only in the open palette and label any partial frontier there.

Give readers a matched decision comparison for twelve minutes without prompts. Before they reopen search or receive a checklist, ask for an unaided account of the conclusion, deciding evidence, material uncertainty, and next permitted action. Score those four items with a blinded rubric. Afterward record mental effort and frustration with NASA-TLX plus the exploratory attention and control questions. Separately ask them to open capability search and find a named item. Track first action, wrong route, and whether a partial result is mistaken for a complete inventory. This study was not run.

Use two search fixtures with the same two candidates. One has `completeness_status="complete"`; the other has `"budget_cutoff"` and a nonempty incompleteness reason. A matching count with different completeness is the semantic control. Keep the review-required positive state and the incomplete-sample unknown state visible in both shells. If either changes, the comparison is invalid.

At keyboard-only checkpoints, verify skip-to-content, Search and Help focus, route labels, and visible focus. At 320 CSS pixels and 200% zoom, check that the decision text and fixed bottom navigation remain reachable without two-dimensional scrolling or overlap. WCAG 2.2 specifies reflow at 320 CSS pixels and visible keyboard focus. WAI-ARIA defines `aria-current` for the visually indicated current member of a related set. [WCAG 2.2](https://www.w3.org/TR/WCAG22/#reflow) · [WAI-ARIA 1.2](https://www.w3.org/TR/wai-aria-1.2/#aria-current)

The proposed count removal is static, so reduced-motion preference should leave geometry and behavior identical. Keep the full labels, current route, review state, and search results unchanged. Keep the existing shell if removal does not improve unaided reasoning or perceived control, or if it lowers correct Search discovery. P03, P10, and P25 apply to frontier information reaching its consumer. P04 and P05 keep unknown status and candidate authority distinct. P13 favors a small shell change. The unresolved labels are `surface_missing` for positive partial results and `semantic_test_missing` for the human outcome. A falsifier is equal or worse reasoning/control with lower action discovery in the quieter arm.


## Scope overlap

[Synthesis](../synthesis.md) and [followup](../followup.md) keep decision evidence visible. [Motion](../interactions/motion-00.md) and [interruption](../interactions/interruption-00.md) study live changes. [Visual](../interactions/visual-00.md) and [studio](studio-00.md) cover hierarchy and reflow; [visualcraft](visualcraft-05.md) covers loading skeletons. This case isolates a passive count during unchanged work.
