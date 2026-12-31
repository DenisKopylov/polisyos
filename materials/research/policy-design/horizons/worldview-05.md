# Show CycleBoard Observation Gaps Only Against a Verified Source Window

*Candidate research — Cycle Board consumer.*

## Decision

Reuse the existing observation lifecycle owner for acquisition progress and authorized rechecks. Connect it to Cycle Board only after the source owner binds an expected feed roster, exact windows, and read results. Keep the G8/G1 health panel within its declared readout purpose.

## Confirmed local path

`policy-engine/src/polisyos/runtime/http/services/cycle_board_projection.py:664` (`CycleBoardProjectionService._compose`) composes governed rows, source entries, historical summaries, and movement records. Its contract at `policy-engine/src/polisyos/runtime/http/services/cycle_board_contracts.py:131` (`CycleBoardCoverageGap`) scopes known capstone and legacy-fixture rows with `known_row_count` and `exhaustive=false`. Row facts carry values or typed absences. The projection has no expected observation windows or measured time extents.

`policy-engine/src/polisyos/runtime/http/services/cycle_board_health.py:354` (`build_cycle_board_health`) returns five G8 signals. Global mode can report only stored known-seed recall. V2 is an operator rehearsal. Campaign status, source verification, and current freshness stay `not_established`. `policy-engine/apps/runtime-dashboard/src/features/runs/components/CycleBoardHealth.tsx:163` (`CycleBoardHealth`) renders signal, value, window, sources, and uncertainty in a semantic table. `policy-engine/apps/runtime-dashboard/src/features/runs/api/useCycleBoardHealth.ts:171` applies `never_cache_authority`. `policy-engine/apps/runtime-dashboard/src/features/runs/components/CycleBoardHealth.test.tsx:302` checks that refresh and 503 clear old values. The main projection is separate.

There is a reusable producer seam. `policy-engine/src/polisyos/runtime/http/services/control/observation_lifecycle.py:1025` (`ObservationLifecycleService._read`) reconstructs scheduled, awaiting-receipt, cancelled, and settled operations, plus source sequence progress from signed provider receipts. `ObservationProgress` exposes `requested_through`, `verified_through`, and `has_gap`, without sample values or time-window mapping. `policy-engine/src/polisyos/runtime/http/routes/observation_lifecycle.py:169` (`read_observation_lifecycle`) and `:206` (`recheck_observation_lifecycle`) expose the API. Its container owner is optional, and Cycle Board does not consume it. It can supply acquisition state when configured, but cannot prove a zero-valued sample or time-bucket absence.

## External comparison

EarthScope’s [Station Monitor](https://ngf.earthscope.org/app/station_monitor/) plots selected station waveforms. Its `_REALTIME` membership and operator-maintained metadata can coexist with missing data. The [MUSTANG Databrowser](https://ds.iris.edu/mustang/databrowser/) selects metric, plot, time span, and channel. Its prototype [`ts_channel_gap_list`](https://service.earthscope.org/mustang/metrics/docs/1/desc/ts_channel_gap_list/) returns UTC gap bounds and duration from availability extents. The [`num_gaps` metric](https://service.earthscope.org/mustang/metrics/1/query) reports measured daily counts, where zero is a value.

The [Wilber FAQ](https://ngf.earthscope.org/ds/support/faq/62/why-does-wilber-report-no-data-found/) separates in-service metadata from data receipt and recent delay from older gaps. A [July 2026 outage notice](https://ngf.earthscope.org/news/fdsnws-availability-web-service-outage-and-changes) records a 410 shutdown while some archive-derived metrics remained available. [FDSN Commonalities 1.2](https://www.fdsn.org/webservices/FDSN-WS-Specification-Commonalities-1.2.pdf) defines 204 as no matching data and 503 as service unavailability. This seismology-specific evidence does not define PolicyOS authority.

## Proposed interaction

Use one row per producer-declared expected feed and window. For a synthetic `feed-A`, the bound schedule expects six five-minute windows from 09:00 to 09:30 UTC, with a ten-minute arrival allowance.

- At 09:06, after the 09:00–09:05 window closes, the signed source artifact reports `arrivals = 0` with source time and content hash. Render an observed zero point.
- At 09:11, the 09:05–09:10 acquisition is `awaiting_receipt`. Render pending acquisition and leave the interval unresolved.
- At 09:20, a valid empty response for that closed expected window establishes a gap. A plain missing artifact does not.
- At 09:22, a provider-authenticated status reports the feed unavailable for 09:15–09:20. Keep this source state separate from the empty response.
- At 09:30, the expected 09:10–09:15 publication has no bound receipt after its deadline. Show publication missing only if the publisher’s expected set and deadline are independently bound.
- At 09:32, an optional observation-detail read returns 503. Clear its current values, as the existing health path does. The loaded main packet and export stay unchanged. A latest verified detail may remain available only as a separately permitted historical read, labelled with its own source time, hash, and historical scope.

A keyboard-operable “Check interval” performs one scoped read and opens its request, response, receipt, source time, and authority purpose. Do not poll continuously. Show “Recheck source” only when a current lifecycle edition, matching source, permission, and budget admit it. A read failure offers a read retry. Label source, provider-check, publication, and projection times separately.

Provide a static table with every expected window, status, value, source, times, and permitted action. The strip pairs text and patterns with color and has no hover-only meaning. Keep controls in chronological keyboard order. W3C’s [table guidance](https://www.w3.org/WAI/tutorials/tables/) requires associated headers, and [WCAG keyboard guidance](https://www.w3.org/WAI/WCAG22/Understanding/keyboard.html) requires keyboard equivalents. No autoplay or motion is needed.

## Pattern pass and falsifier

P01/P02 cover the missing producer bridge. P03–P05 cover the surface, composed states, and authority. P08 separates observation, check, publication, and projection times. P10/P37/P38 require evidence for the expectation denominator and actual gap. P13/P27 favor the canonical owners. Outstanding labels are `producer_missing` for source-window results, `bridge_missing` to Cycle Board, `surface_missing` for per-window availability, and `semantic_test_missing` for the distinguishing behavior.

A falsifying replay preserves all six windows and compares a verified zero, empty result, pending acquisition, feed-down receipt, missing publication receipt, and failed detail read. Zero stays zero, and 503 does not create a gap. Keep the main packet/export unchanged. If a deployed producer already emits the complete per-window evidence and Cycle Board consumes it with matching authority and permissions, no new producer is needed. No probe or UI replay was run.
