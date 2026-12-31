# Interruption 05 — Bind run announcements to the accepted status revision

*Candidate research.*

## Decision

For a mounted run detail, announce a changed status only when it belongs to the latest accepted readback for that run. While its refresh is unresolved, keep the prior status visible and label it as the last read status. A canceled or superseded request must not announce success or replace that state. Coalesce updates by run identity and comparable event/readback revision so a burst produces one current summary. It is a UI projection, not policy authority.

## Confirmed path

`AppProviders.tsx::AppProviders` mounts `LiveAnnouncerProvider`. The route shell mounts `RunsLiveProvider` around the application frame in `routes.tsx::AppProvidersRoute`. In `RunsLiveProvider.tsx`, `onMessage` dispatches the parsed event, invalidates run queries, then announces a `run.status` event using its run ID and status. The invalidation is launched with `void`; the announcement does not wait for a readback. The parsed event has a cursor, but the announcement callback drops it. `LiveAnnouncer.tsx::announce` accepts only text and politeness. It clears that channel's current text and schedules a replacement after 10 ms. Polite and assertive have separate timers and regions; same-channel calls coalesce only until 10 ms expires. After insertion, no run or request key lets the provider retire the message. `clearAnnouncements` exists, but the only caller found is the provider test.

The mounted run detail renders query-derived `run.status` in a normal Badge, not a live region. An event can be announced before the visible query status changes. `LiveAnnouncer.test.tsx` and `RunsLiveProvider.test.tsx` advance fake timers and assert DOM text; they do not inspect a browser accessibility tree or assistive-technology output.

`AnimatedNumber.tsx` is exported but has no production caller found in dashboard source. It animates opacity and offset only; its target number is already text. Keep it as a synthetic transition stressor, not proof of current frame announcements. This differs from `motion-10.md`, which concerns signed-record retention during verification refresh.

## Evidence and alternatives

WAI-ARIA 1.2 gives `status` an implicit polite and atomic live region. It describes polite updates as low priority and generally non-interrupting, while assertive updates may clear queued speech. The priority values guide user agents and assistive technologies; they do not define a cancelable application queue or guarantee a spoken sentence. [WAI-ARIA 1.2, live regions and status/alert roles](https://www.w3.org/TR/wai-aria-1.2/#aria-live)

WCAG SC 4.1.3 covers status text about action results, waiting, progress, and errors. Its guidance warns that frequent live updates can make an application chatty and separates programmatically exposed status from moving focus. It does not require announcing every internal transition. [Understanding WCAG 2.2, SC 4.1.3](https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html) The APG alert pattern also warns about frequent interruptions and disappearing alerts. [WAI-ARIA APG, Alert Pattern](https://www.w3.org/WAI/ARIA/apg/patterns/alert/)

React Aria's source at commit `73d8be4` uses persistent polite and assertive `role="log"` regions, appends one child per message, removes it after seven seconds, and clears by channel. It preserves event history but lacks request-revision binding, so it does not solve stale semantics. [React Aria LiveAnnouncer source](https://raw.githubusercontent.com/adobe/react-spectrum/73d8be4/packages/%40react-aria/live-announcer/src/LiveAnnouncer.tsx)

ARIA-AT's Alert plan asserts conveyed role and text for JAWS, NVDA, and VoiceOver; its linked candidate report is marked unapproved. It covers one alert, not canceled refreshes, update ordering, or current-state discernment. [ARIA-AT Alert test plan](https://github.com/w3c-cg/aria-at/issues/424), [candidate Alert report](https://aria-at.w3.org/embed/reports/apg/alert). APG says support data does not prescribe exact speech or prove an application's user experience. [WAI-ARIA APG, Assistive Technology Support Tables](https://w3c.github.io/wai-website/ARIA/apg/about/at-support-tables/)

## Two-clock replay

On the application clock, mount run `R-42` at `pending` with focus on its Evidence control. Cursor 8 reports `review_required`, starts invalidation, and reaches the polite DOM slot after 10 ms. Before it settles, cursor 9 reports `completed`; the first refresh is canceled or superseded and the latest readback commits. Keep a 600 ms visual transition running during the sequence. This is synthetic because `AnimatedNumber` has no mounted caller.

On the assistive-technology clock, record the DOM role/text, browser accessibility tree and platform events, actual output by browser/screen-reader version, and whether the current status can be identified afterward. The first event may be coalesced, replaced, or already queued when the final readback commits. That outcome cannot be inferred from `aria-live`, a test ID, or a JSDOM assertion. Keep an unrelated assertive alert identical in every replay and verify it stays in its own region. Preserve focus, the final status, and all chart values across the animation and reduced-motion variant. No real-user discernment evidence was collected.

Compare the current 10 ms replacement with an append-only log queue and a revision-gated summary. Prefer the revision-gated summary: retain the readable last-read status with a pending-refresh label, announce only a changed latest readback, and suppress a superseded event before DOM insertion where possible. Make each message include the run identity. No application mechanism can promise to retract speech already emitted to an assistive technology, so the persistent current status remains the place to verify what is true now.

Pattern pass: P02, P04, P08, and P10. The event-to-readback revision join is `bridge_missing`; the canceled/out-of-order accessibility outcome is `semantic_test_missing`. The recommendation is falsified if an end-to-end replay shows that the current path already binds event cursors to the visible run snapshot and no stale output across supported AT combinations. The first practical consequence is a synthetic mounted-route replay that records DOM, accessibility API events, and actual AT output without changing unrelated alerts or focus.
