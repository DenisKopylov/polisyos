# A read-only calendar can show how a deadline was counted

**Decision.** Should PolicyOS offer a voluntary calendar breakdown when a case already has a produced deadline, or keep its explanation as a dated ledger? Recommend an optional calendar beside the ordered ledger when a verified deadline artifact exists. Bind its trigger, rule edition, cutoff timezone, closure source and replayable day classifications. The producer retains calculation authority.

## Confirmed local path

`TrajectoryCommitment.due_on` is input to `policy-engine/src/polisyos/runtime/quality/policy_trajectory.py::_calendar`, which emits daily `TrajectoryDay` rows with `on`, cost and `unresolved_cost_ids`. Its test checks costs at supplied due dates and pending exposure. `read_policy_trajectory()` replays a persisted shadow candidate and records that no payment or issuance is executed. This is the closest daily projection. It does not derive a deadline from an appeal or receipt date. Its service queue models a scenario and does not schedule appeals or reminders.

The appeal chain binds `AppealPerturbation` to one evidence ref and affected instance. `InstitutionalEvidenceEvent` separates `issued_at`, `received_at` and `effective_at`. `run_lifecycle.py::_publish_monitor_decision_validity_event` resolves and bridges the monitor event, marks the packet `REVIEW_REQUIRED` for ordinary appeal posture and enqueues an outbox event. `epoch_staleness_projection.py` projects the source ref. This produces an appeal review signal, not a day-count deadline. `TimeSemantics` handles model periods; `TimelineService` summarizes run traces. Closest prior notes, `../interactions/continuity-03.md` and `../interactions/appeal-00.md`, cover cash calendar and appeal timing.

In this inspected appeal flow the deadline calculation producer is `producer_missing`. For a supplied final date, its day-level trace is `artifact_missing` and the proposed explanation is `surface_missing`.

## External evidence and boundary

The date-fns v4.1.0 `addBusinessDays` source uses `isWeekend`; its test maps Friday, January 10, 2020 plus one business day to Monday, January 13. This supports arithmetic, not a jurisdiction’s closure set or filing rule. [date-fns implementation](https://github.com/date-fns/date-fns/blob/v4.1.0/src/addBusinessDays/index.ts#L15) · [matching test](https://github.com/date-fns/date-fns/blob/v4.1.0/src/addBusinessDays/test.ts#L16)

React Aria exposes selected, unavailable, disabled and focused cell states. Its keyboard test confirms an unavailable date cannot be selected. The W3C APG date picker uses a selectable grid with arrow and page-key navigation. A read-only explanation should use table semantics and text labels. [React Aria source at commit `791377f`](https://github.com/adobe/react-spectrum/blob/791377f/packages/react-aria-components/src/Calendar.tsx#L400) · [keyboard test](https://github.com/adobe/react-spectrum/blob/791377f/packages/react-aria-components/test/Calendar.test.js#L466) · [W3C example](https://www.w3.org/WAI/ARIA/apg/patterns/dialog-modal/examples/datepicker-dialog/)

USWDS’s Q3 2023 study involved five participants with visual impairments, including three screen-reader users. All three had date-picker keyboard difficulty; two preferred typing and one preferred a dropdown. One could not tab to the calendar icon, and one saw it disappear in high-contrast mode. The study covered date entry, not deadline explanations. Keep the ledger visible and test the actual view with AT and forced colors. [USWDS Q3 2023 findings](https://github.com/uswds/uswds/wiki/Usability-research-findings-for-Q3-2023)

## Small reference example

This synthetic rule makes no claim about any jurisdiction. R6 counted three calendar days after receipt. R7 superseded it on December 1, 2026 and counts three weekdays after receipt, with a 17:00 America/Chicago cutoff and supplied closures. A trigger arrived Friday, December 4, 2026 at 15:20 local time. Under available weekday inputs, R7 produces Wednesday, December 9 at 17:00.

| Date | R7 explanation |
| --- | --- |
| Fri Dec 4 | Trigger receipt; excluded by the start convention |
| Sat Dec 5, Sun Dec 6 | Excluded as weekend days |
| Mon Dec 7 | Counted day 1 under available inputs; closure list completeness is `not_established` |
| Tue Dec 8 | Counted day 2 |
| Wed Dec 9 | Counted day 3; candidate date, 17:00 local |

A verified Dec 7 closure moves day 3 to Thu Dec 10 on replay. R6’s historical result was Mon Dec 7. Show its version and effective interval. Keep R7 visibly limited while closure scope is unresolved.

## Interaction, experiment and pattern pass

Keep the producer’s date, status, as-of time and unresolved inputs in the headline. `Show date calculation` opens a read-only month table and ordered day ledger from one bound artifact. Each row gives the full date, count ordinal or exclusion reason and rule ref. Use a native table caption, full weekday headers, text status and no cell tab stops. Enter or Space opens the disclosure and focus stays on its heading. Screen readers use table navigation. Month buttons, if needed, change only the viewed month. Honor zoom, forced colors and `prefers-reduced-motion` without animated flips.

Pin the view to exact calculation and rule versions. A new source or rule labels the old result historical, announces a newer calculation and preserves focus and scroll. Reopening the old artifact replays its original date. The calendar cannot schedule a reminder, file an appeal or promote an unresolved date.

A proposed, unrun voluntary comparison would counterbalance summary plus the same ordered ledger against summary plus that ledger and an optional calendar. On two synthetic cases, ask readers to identify the third counted day, an excluded weekend, the rule version and unresolved closure. Record errors and confidence across keyboard, screen-reader, zoom and forced-colors paths. Verify a Dec 7 closure moves the producer replay to Dec 10. The negative control adds a Dec 12 closure outside the interval; output and status stay the same. If it adds no useful signal, retain the ledger. No participants or experiment were run, so no ability claim follows.

**Pattern pass.** P02/P03/P04/P05/P07/P08/P09/P10 apply. Risks include a date appearing authoritative, missing rule history, conflated receipt/effect/cutoff times and hidden closure uncertainty. Reuse the daily projection only after binding it to a produced deadline artifact. Acceptance requires equal replayable calendar and ledger classifications, R6/R7 history, removal of closure evidence restoring `not_established`, and the unchanged out-of-interval control.
