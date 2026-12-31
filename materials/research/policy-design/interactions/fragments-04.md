# Preserve reading position when authority changes

**Decision.** When a run’s basis or access changes during document traversal, preserve the exact reading context while it remains authorized. Disclose the change beside the affected content and action. Move focus after an explicit route commit or when the focused node must be removed, then land on an explanation of the new state.

## Confirmed route

`RunInspectorContext.tsx` calls `useRunLiveUpdates`. A “runs.byId run.snapshot” event invalidates run queries. The regular Runtime response supplies decision_validity_status and decision_superseded_by_ref. `RunDetailLayout.tsx::RunInspectorContent` shows “Open decision successor” only when that response says superseded and gives a reference. The live event itself establishes no basis change.

`AuthzProvider.tsx` verifies only a successful, non-fetching, non-paused auth/me response. In `RunDetailLayout.tsx`, canOpenEvidence swaps “Open evidence” from a `PrefetchButton` link to a disabled native button. A pending check and a verified refusal both use that branch. Replacing a focused link can remove the command and reading location.

A direct **/runs/:runId/governance?surface=disputes** request resolves to a panel gated by runs.review. Its scroll effect runs only while the selection is available. If the tab disappears, the layout replaces the route with the first visible tab. `routes.tsx::AppFrame` focuses #main-content after a pathname change if focus is no longer inside it, but gives no access reason. Same-path refreshes do not run this focus effect.

**Inference and gap.** Server gates remain, but focus disclosure does not. The missing link binds basis, permission, focused command, deep link, and fallback explanation. This path has surface_missing and semantic_test_missing for dynamic reading behavior. [Motion-04](motion-04.md) covers an immutable artifact after source change. This case concerns the run route and its controls.

## Trade-off and recommendation

An immediate replacement or redirect protects the route boundary with little UI state, but can discard the section in view and leave a generic unavailable label. Preserving reading context improves continuity, but can make historical content look current.

Keep the reading context only while its read permission remains established. Let the verified Runtime response own the basis statement and auth/me own permission. Show the exact artifact reference and verified-as-of time when available, separate from refresh or detection time. Keep “superseded,” “access unverified,” “access refused,” and “successor unreadable” distinct. A successor 403 limits this reader’s access and does not establish that no successor exists. The server still guards activation.

- **Explicit navigation.** On “Open successor,” focus the destination heading or exact readable target after route commit. If the requested panel is unavailable, explain why at the landing point. React Router leaves pending UI to the app for route navigation. [Pending UI](https://reactrouter.com/start/framework/pending-ui).
- **Asynchronous update.** Keep the current semantic section and viewport. Update one persistent status region already in the document, announce the full change without moving focus, and show the same reason beside the action.
- **Focus rescue.** Keep a newly unavailable command discoverable with its reason and block activation in application logic. aria-disabled reports state but does not enforce it. If the protected panel must unmount, focus a stable fallback heading naming the panel and access state. Keep it visible under narrow viewports and zoom.

WCAG 4.1.3 covers status updates that do not take focus. APG guidance balances tab-order efficiency with discoverability of unavailable controls. [Status Messages](https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html), [Keyboard Interface](https://www.w3.org/WAI/ARIA/apg/practices/keyboard-interface/), [aria-disabled](https://www.w3.org/TR/wai-aria-1.2/#aria-disabled). Focus order must preserve meaning, and focused content must not be fully obscured. [Focus Order](https://www.w3.org/WAI/WCAG22/Understanding/focus-order.html), [Focus Not Obscured](https://www.w3.org/WAI/WCAG22/Understanding/focus-not-obscured-minimum). Scroll anchoring can reduce movement when content above the viewport changes, but its anchor is a DOM node, not evidence identity. [CSS Scroll Anchoring, Working Draft](https://www.w3.org/TR/css-scroll-anchoring/). The dashboard motion rules prohibit animating data changes, so use a static transition and honor reduced motion.

## Mixed case and distinguishing replay

A reviewer reads Governance through **?surface=disputes** with focus on “Open evidence.” A run.snapshot triggers a refetch. Runtime confirms the open decision was superseded and names a successor while auth/me is refreshing. Say the basis changed and access is unverified. Keep the old artifact only if historical access remains allowed. Withhold the successor action until its reference resolves and evidence permission is verified. If permission is refused, land on the authorized overview with a reason. Do not turn a pending check into denial.

Replay unchanged, superseded, unavailable-reference, and permission transitions at a narrow viewport and 200% zoom. Compare explicit successor navigation with an in-place update. Record URL and artifact identity, announced state, active element, visible focus, section identity, scroll position, and whether unauthorized activation reaches the server. Include a supported screen-reader/browser pair. The control is an unchanged snapshot followed by an unchanged authorized Runtime response. It should cause no focus move, scroll, announcement, or action replacement. Falsify this recommendation if the existing route explains each state without losing semantic orientation, or if the unavailable command can still activate or makes keyboard order misleading. No browser or assistive-technology replay was run.

**Pattern pass.** P03 covers external status projection, P04 mixed basis and permission states, P05 the authority boundary, P08 distinct evidence and refresh times, P09 the owned unavailable-state notice, and P10 semantic adequacy. The acceptance signal is accurate recovery of which edition is open, why an action is unavailable, and what remains permitted.
