# Keep the next action visible during fleet updates

## Decision

For the Runs list, reserve one localized, nonrepeating cue for a verified change in what the reader can do or an actual deadline transition. Keep status, eligibility, deadline, and blocking reason in persistent text. Status changes with unchanged eligibility, background row movement, heartbeats, and repeated snapshots receive no cue. Motion may point to a producer-backed action. Permission remains with its producer. Whether selective motion helps readers find a change faster than static text remains open.

## Current path

`RunsListPage` requests 50 runs, uses `VirtualTable` above 30 rows, and renders neutral status and terminality badges. Its polite atomic region names the active run, status, and position. When the selected ID leaves results, an effect sets `activeRunId` to the first displayed ID. That selection change does not establish where browser DOM focus moved. Tests cover keyboard movement and retaining the source row when a pending destination disappears. They omit removal of the actually focused row.

`RunsLiveProvider.onMessage` refreshes its heartbeat timer on each SSE frame. It sends typed `run.status` and `governance.waiting` events to a global polite announcer and invalidates details for their run. A generic `runs.snapshot` invalidates the list without entering that announcement branch. Parsed heartbeats do not invalidate queries. The selected-run region may also speak status or position, so foreground status can reach two live regions. Poll fallback runs every 10 seconds.

There is a transport source of list work. `_build_runs_live_payload` sets second-resolution `cursor` and `generated_at`, while `_payload_signature` hashes the full payload. With unchanged rows and advancing timestamps, `_stream_payloads` can emit another snapshot. A 750 ms client deduper bounds bursts, but a semantically unchanged list may still be refetched. This inference follows from producer and consumer code. Request rates were not measured. The snapshot contains `decision_review_required` and `decision_validity_status`, absent from list badges. No current surface rule composes displayed status, review eligibility, deadline, and cue priority. This is `semantic_test_missing`.

## Evidence and choice

Rensink, O’Regan, and Clark’s flicker experiments showed that large changes can go unnoticed when transients are masked, and verbal cues can help find a change. The study did not test live tables or repeated status signals. [*To See or Not to See*, 1997](https://cim.mcgill.ca/~clark/vmrl/web-content/papers/jjclark_psych_sci_1997.pdf#page=1)

Baudisch et al. tested a local afterglow in a 5-by-8 widget grid with 12 students. Median undo time fell from 9.35 to 7.17 seconds, without a significant error-rate difference. Afterglow was more distracting in a distractor condition. This supports a bounded cue as a candidate. [*Phosphor*, UIST 2006, studies 1–2](https://www.microsoft.com/en-us/research/wp-content/uploads/2016/02/uist2006-phosphor.pdf#page=5)

Heer and Robertson’s two controlled chart experiments found animation benefits varied by task, and complex staged transitions could increase errors. Mark et al.’s 48-person simulated email study found interrupted work finished faster without lower quality, while reported stress and effort rose. Neither study measures simultaneous console updates. [Heer and Robertson, InfoVis 2007](https://jheer.org/publications/2007-AnimatedTrans-InfoVis.pdf#page=7) · [Mark et al., CHI 2008](https://www.ics.uci.edu/~gmark/chi08-mark.pdf)

Headlamp’s pod list had a stale status icon when readiness changed because its memoized cell compared only a reason string. The merged repair adds the Ready condition and manual reproduction steps. The PR has no dedicated semantic test. Equal visible status text can conceal a different state. [Issue #4905](https://github.com/kubernetes-sigs/headlamp/issues/4905) · [fix #5059](https://github.com/kubernetes-sigs/headlamp/pull/5059)

WAI-ARIA defines `status` as polite and atomic and says updates should not move focus. WCAG 2.2 calls for pause, stop, hide, or update-frequency control for qualifying auto-updates. Its AAA animation criterion supports disabling interaction-triggered motion. Keep readable text and action state with reduced motion. [WAI-ARIA 1.2](https://www.w3.org/TR/wai-aria-1.2/#status) · [WCAG 2.2 SC 2.2.2](https://www.w3.org/TR/WCAG22/#pause-stop-hide), [4.1.3](https://www.w3.org/TR/WCAG22/#status-messages), [2.3.3](https://www.w3.org/TR/WCAG22/#animation-from-interactions)

Compare static text, a pulse for every row/status change, and a selective cue for verified eligibility or deadline changes. Static text is a serious rival if it makes the changed action easy to locate. Current studies leave human detection benefit open.

## Distinguishing replay

Use the real route at 1440×900 with 48 synthetic rows, crossing the 30-row virtualization threshold. Apply a `running` filter and keyboard-focus `run-017`. Replay (1) a heartbeat at 1s, (2) unchanged rows with advanced cursor/time at 2s, (3) `run-021` becoming review-eligible while status stays `running` at 3s, (4) `run-022` changing `running` to `completed` while eligibility stays fixed at 4s, (5) background `run-023` leaving the filter at 5s, (6) focused `run-017` leaving it at 6s, and (7) a synthetic deadline passing at 7s while `run-024` remains contested and blocked.

Replay all three policies with the same inputs and order. Record `activeRunId` separately from `document.activeElement`, scroll, row membership, action state, visible text, live-region text, and announcement count. Background changes should retain actual DOM focus. On focused-row removal, test a handoff to the named list container and one scoped announcement. Keep a blocked deadline’s reason visible and action disabled. Reduced motion removes transient cues while preserving text, order, eligibility, announcements, and tab behavior. Heartbeat and timestamp-only snapshot are no-op controls.

This replay checks route output, focus, and announcement scope. It does not measure human detection or decision time. Cue benefit remains an inference pending a reader study. Falsify the selective policy if it obscures the blocked reason, announces background churn, changes focus, or fails to improve correct action finding in that study.

## Pattern pass

P04 requires composed status and eligibility, P05 keeps permission with the producing authority, and P09 distinguishes urgency from warning lifecycle. P03 keeps meaning inspectable, P10 needs semantic controls, and P13 caps ambient cost. Accept matching action and text across motion settings, no cue for heartbeat/no-op transport, and stable focus.
