# Keep a reviewer’s reading anchored when its source changes

**Decision.** Keep the selected immutable artifact in the RunDetail operator/reviewer reader when a source revision is reported. Cue it and any verified successor, with explicit **Compare** and **Open successor** actions. Once the authoritative response verifies invalidation, promptly block actions that depend on the old basis. Historical display follows its read permission.

## Confirmed path

`RunDetailLayout.tsx` links a superseded run’s exact `decision_superseded_by_ref` to `/artifacts/:artifactId` in reading mode. `useRunLiveUpdates.ts` treats `runs.byId` `run.snapshot` as a wake-up hint and invalidates run projections. Only the normal authoritative run response can verify this decision artifact’s scoped currentness and provide its exact successor ref.

`features/artifacts/route.tsx` and `ArtifactInspectorPage.tsx` own reader scope, typed ref, manifest and content guards. Its URL preserves ref, tab, and mode, but no originating run or section anchor. `DecisionCardView.tsx` renders a monograph with local reading progress. `useArtifactContent.ts` keys content by ref and validates profile, so a successor is another immutable record. `generatedAt` is producer time. The freshness braid reports connector health and has `sourceAsOf` null.

Metadata `source_claim_revision` and manual recheck live in separate, unbound `SourceClaimsPanel.tsx`, not this reader. The missing `bridge_missing` is scoped run-level currentness status plus exact `decision_superseded_by_ref` reaching an open artifact reader. `surface_missing` is its cue. This binds only the decision artifact, not every source claim. Raw events carry no claim authority.

## Options and recommendation

| Approach | Benefit | Cost |
|---|---|---|
| Replace the open content automatically | Shows a new packet without another action. | Changes the record during review and can move the cited passage. |
| Keep the opened version and offer a cue and comparison | Preserves the cited record and makes a version change explicit. | Requires an action to switch. |

Choose the second approach. GitLab keeps merge-request diff versions selectable and exposes deliberate comparisons and links to new changes ([version flow](https://docs.gitlab.com/user/project/merge_requests/versions/)). React Virtuoso’s open-source component derives stable list keys with `firstItemIndex` ([production source](https://github.com/petyosi/react-virtuoso/blob/main/packages/react-virtuoso/src/Virtuoso.tsx#L166)). Its message-list API describes explicit prepend anchoring ([scroll-modifier docs](https://virtuoso.dev/message-list/scroll-modifier/)). Apply that semantic-anchor principle here. A diary study found poor support for resuming interrupted complex work, motivating continuity as a hypothesis ([Czerwinski et al.](https://www.microsoft.com/en-us/research/publication/a-diary-study-of-task-switching-and-interruptions/)).

## Proposed states and authority

Bind run, temporal scope, opened ref and profile, section id, owner evidence `as_of`, rule version, and exact verified successor ref. Keep evidence `as_of`, invalidation or detection time, run snapshot time, and artifact generation time distinct. Fetch time is query lifecycle.

A typed unverified successor notice gets a static “Possible source update reported. Checking currentness.” cue and leaves currentness unresolved. High-authority actions requiring current evidence wait for independent validation in the normal authoritative response. A bare `run.snapshot` is only a refresh hint and creates no source cue. For a verified successor, say the reader is on the earlier artifact. Offer **Compare** only after both refs resolve and corresponding sections exist. **Open successor** preserves run, temporal scope, reading mode, and section anchor in the URL. If the section changed, land at its parent heading and say so. Use a polite `role=status` region without moving focus. Let readers dismiss the cue while keeping any action restriction visible where it applies. WAI-ARIA describes status for advisory updates, and WCAG requires user control over automatically updating content beside other content ([WAI-ARIA 1.2](https://www.w3.org/TR/wai-aria/states_and_properties/#status), [WCAG 2.2, SC 2.2.2](https://www.w3.org/TR/wcag/#pause-stop-hide)). Keep actions keyboard reachable without required motion. Browser scroll anchoring can reduce layout shift but does not preserve semantic identity through changed sections ([CSS Scroll Anchoring](https://www.w3.org/TR/css-scroll-anchoring-1/)).

When the run-level response verifies this decision as superseded, mark the bound basis historical and block dependent action even if successor disclosure or content is unavailable. A 403 from the successor endpoint limits only this reviewer’s successor access. It does not establish invalidation. Keep prior content only with historical access. Otherwise retain its section location with a withheld placeholder.

**Mixed example.** Revision 4 is open at “Evidence limits.” A run snapshot prompts refetch. The response confirms `superseded` with revision 5’s exact ref, but reading it returns 403. Keep revision 4 only if history access is allowed, block dependent action, and say the verified successor cannot be inspected. Do not compare without both refs. If the response says `active`, clear the cue and resolve the action gate. A bare snapshot changes neither.

**Pattern pass.** P02 event-to-reader bridge, P04 currentness states, P05 status/authority boundary, P07 rule replay, P08 time roles, P09 warning lifecycle, and P10 semantic comparison. Generated summaries stay candidates until source events and artifact refs resolve.

## Distinguishing check

In an integration harness, hold focus in a citation list. A stale `run.snapshot` followed by an authoritative `active` response yields no source cue. An unverified successor notice leaves currentness pending until an authorized response resolves it. Then verify that `superseded` with exact successor ref, delayed content, and an out-of-order stale response preserve the original ref and section while blocking dependent action server-side. A 403 limits successor inspection. Keyboard **Compare** and **Open successor** preserve run, temporal scope, and section.

**Control.** A changed `generated_at` alone does not create a revision cue or move the reader. The recommendation is falsified if a normal route trace carries verified scoped invalidation and successor refs into the open reader, preserves its semantic anchor through late rerenders, and blocks stale actions before use.
