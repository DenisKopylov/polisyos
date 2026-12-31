# Keep the shared row stable while readers sort locally

**Decision.** Extend the existing realtime review surface with an explicit, ephemeral shared-row locus for two people investigating the same policy evidence. Each reader keeps local ordering, filters and keyboard focus. The shared locus identifies a row and leaves its view local.

## Confirmed path and absence

`policy-engine/apps/runtime-dashboard/src/features/runs/routes/RunsListPage.tsx` is the clearest table path. It renders rows keyed by `run_id`, tracks `activeRunId`, supports j/k and arrow navigation, and announces the active row and visible ordinal through `role="status"`. `shareRunsView` copies filters and page cursor into a URL but omits the active row. This table has no sortable headers today. The generic `shared/ui/DataTable.tsx` uses a native table, caller-supplied `rowKey`, and scoped headers, without sort or collaboration state.

The closest collaboration owner is `app/realtime/useReviewCollaborationSurface.ts`. It subscribes to presence, normalized x/y cursor, and lease channels. Pointer movement produces a cursor. Focus or mouse entry acquires a surface lease. `runtime/http/services/review_collaboration.py` admits only `review.cursor`, `review.lock`, and `review.presence`. No event binds a collaborator to a table row, artifact edition, or displayed status. The row-locus capability is `absent/unallocated`. A pixel cursor is not a row reference. Read-only follow must not acquire the edit lease.

## Evidence and options

TanStack Table’s current `createSortedRowModel` orders rows by local sort state and falls back to source index when values tie. Its tests verify display indexes after ascending and descending sorts and preserve the original order when a sort column disappears. Ordinal positions are computed for one view, so a shared target should use row identity and edition. ([sort implementation](https://github.com/TanStack/table/blob/main/packages/table-core/src/features/row-sorting/createSortedRowModel.ts#L96-L166), [row-model tests](https://github.com/TanStack/table/blob/main/packages/table-core/tests/implementation/features/row-sorting/createSortedRowModel.test.ts#L58-L115))

WAI-ARIA describes a table as a static tabular structure and recommends native HTML table markup. Its sortable example places `aria-sort` on the currently sorted header and uses buttons for sorting. That keeps the sort state understandable in each reader’s view. ([table pattern](https://www.w3.org/WAI/ARIA/apg/patterns/table/), [sortable example](https://www.w3.org/WAI/ARIA/apg/patterns/table/examples/sortable-table/))

Yjs Awareness is a useful analogy for ephemeral, client-owned presence state. Its protocol expires offline clients and does not authenticate awareness payloads. Borrow the lifetime idea while PolicyOS validates resource and audience scope at its server boundary. ([Awareness API](https://github.com/yjs/y-protocols/blob/master/README.md#awareness), [protocol](https://github.com/yjs/y-protocols/blob/master/PROTOCOL.md#4-awareness-protocol))

Metatla and colleagues studied sighted and visually impaired coworkers using graphical and audio-haptic views of shared workplace diagrams. Their qualitative observations describe partners exploring together, then sometimes working on different regions while exchanging updates. The study is small and uncontrolled, so it supports coordinated references and recovery as design concerns, not a proven table behavior. ([Cross-modal collaboration in the workplace](https://sid.eecs.qmul.ac.uk/projects/ccmi/ICAD2012paper.pdf#page=1))

Synchronized sort changes both views and could interrupt a reader traversing a different ranking. Sharing every local selection could also create noisy announcements. Prefer a user-triggered row share with a typed key for review/resource/audience scope, table identity, row ID, and source edition or snapshot. A row absent from another reader’s view stays absent. A stale edition stays marked stale. If authorization suppresses a row, show an access-safe unavailable state without its label or values. Never map a missing row to the item at the same index.

## Interaction and authority

Show the shared row with a visible collaborator label and stable ID, using text as well as color. Receiving an event never moves focus or changes local sort. A `Go to shared row` action may intentionally move the reader to the item. A `Return to my row` action restores their place. Announce share, revision, and unavailable changes through a polite `role="status"` region, and keep the message in a visible panel for later review. The status role is for updates that should not take focus or interrupt the current task. ([MDN status role guidance](https://developer.mozilla.org/en-US/docs/Web/Accessibility/ARIA/Reference/Roles/status_role))

`edition-00` covers preserving an editor’s draft through same-editor reordering. `interactions/inclusion-04` covers one reader’s chart-to-table parity. This case coordinates two read-only readers with different filters and rankings. Shared locus is navigation only. It establishes no receipt, evidence acceptance, assent, review completion, policy confirmation, or publication authority.

## Deciding probe

Use a synthetic table with seven stable IDs. Reader A sorts by impact, with `P-17` at rank two. Reader B sorts by date, with overlapping `P-17` at rank five and local focus on `P-22`. A shares `P-17@edition-4` while B holds edition 3. B sees the ID and stale-edition state, keeps focus on `P-22`, and reaches the row only after activating `Go to shared row` if the resolver confirms access to edition 4. Otherwise the target stays visibly unresolved and unavailable. `Return to my row` restores `P-22`. Then suppress `P-12` for B’s audience and share it. B receives no row label or value, only a generic unavailable state. Change A’s sort direction as the negative control. B’s order and focus must stay unchanged while the shared `P-17` identity remains intact.

Fail if a reorder targets the wrong row, a stale row appears current, a suppressed row leaks content, or a remote update steals local focus. If a row lacks stable identity or edition binding, sharing must remain unavailable. This proposed synthetic semantic test was not run. It does not establish screen-reader behavior across browser/AT combinations or user performance.

Pattern pass: P01/P02 require a real producer-to-consumer bridge. P03 requires a multi-audience projection. P04/P07/P08 cover mixed row status and edition/time semantics. P05 keeps navigation outside authority. P10/P38 require a content-level divergent case. P13 limits mechanism cost. The current shared-row state remains `absent/unallocated`. If built, it should be an ephemeral projection with verification that sort remains local and row identity survives overlap, suppression, and revision.
