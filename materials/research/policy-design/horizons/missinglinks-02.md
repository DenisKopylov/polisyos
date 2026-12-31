# Timetable closure for arrival-by access claims

Candidate research.

## Decision

Which evidence supports an arrival-by claim? Keep stop connectivity fixed. Separate an unrecorded time as a missing cost, no scheduled trip as an operator/date-scoped timetable finding, and no traversable itinerary as a completed time-dependent search over active trips and transfers.

## Confirmed local seam

`AccessibilityData` in `policy-engine/src/polisyos/foundry/methods/catalog/spatial/protocols.py:148-193` accepts origin and destination coordinates, opportunity mass, and an optional `travel_cost_matrix`. It validates array shape. Its fields carry no typed service date, time zone, trip, feed coverage, frequency, or route status. `AccessibilityIndexEstimator.materialize_input` merges caller-bound inputs with fallback state, and `pure_step` consumes the supplied matrix or calculates coordinate distances with `cdist` (`policy-engine/src/polisyos/foundry/methods/catalog/spatial/analysis.py:630-670`). It returns per-origin scores and aggregate mean/max in `SpatialResult`, with no itinerary or pair-level negative reason. `TwoStepFCAAccessibilityEstimator.pure_step` also derives coordinate distances when the caller omits a matrix (`policy-engine/src/polisyos/foundry/methods/catalog/spatial/advanced.py:830-870`). `_registry_boot.py` registers both methods. The inspected test dispatches one fixed matrix and checks score shape (`policy-engine/tests/unit/foundry/methods/catalog/spatial/test_methods.py:126-146`).

Within this spatial path, the caller produces numeric costs and no GTFS schedule producer or temporal reader appears. The proposed transit-specific capability is `absent/unallocated` here. P01/P02 apply if an aggregate score is treated as arrival-by evidence. This extends `edgeatlas-05.md` to time-dependent reachability and applies `revision-01.md` completeness-witness logic to service dates, trips/frequencies, transfers, and cutoffs.

## Schedule semantics and limits

GTFS Schedule measures times from the service day. A trip at 1:35 a.m. the next calendar day can use `25:35:00`. `calendar.txt` defines recurring service and `calendar_dates.txt` applies date exceptions. `feed_info.feed_start_date` and `feed_end_date` describe the range for which the publisher says schedule information is complete and reliable. If that declared range extends beyond active calendar service, the specification treats the covered dates as an explicit no-service assertion. [GTFS Schedule Reference, time, stop times, and feed information](https://gtfs.org/documentation/schedule/reference/) · [GTFS Base, Service Dates, Trips, and Stop Times](https://gtfs.org/getting-started/features/base/)

A declared covered date supports an operator-scoped no-service assertion only after advisory feed coverage has been checked against the operative timetable and all other included operator/service scopes. This negative concerns scheduled service. Real-time status or operational occurrence requires separate verification.

A trip may exist while an exact intermediate stop time is absent. The reference calls for estimated or interpolated times at `timepoint=0` when exact times are unavailable. GTFS can also represent frequency-based service with a headway span and relative stop times, instead of listing each exact departure. The Montreal example has 3-minute and 165-second headways on the Green line. Such input establishes recurring service while leaving an exact arrival-by guarantee unresolved until the evaluator declares its waiting-time treatment. [GTFS Frequencies example, Société de transport de Montréal](https://gtfs.org/documentation/schedule/examples/frequencies/)

Realtime describes current-trip changes. The Trip Updates guide says a missing update means realtime data is unavailable and gives consumers no basis to assume the trip is on time. A `CANCELED` relationship explicitly records removal of a scheduled trip. [GTFS Realtime Trip Updates, StopTimeUpdate and TripDescriptor](https://gtfs.org/documentation/realtime/feed-entities/trip-updates/)

## Options and candidate output

A scalar `None`, infinity, zero, or “no route” row erases the reason for the result. The reader cannot distinguish an unrecorded time, absent scheduled service, a transfer beyond the cutoff, or missing feed coverage. The current Euclidean fallback can turn a missing transit cost into a finite coordinate distance. A temporal assessment costs more to build because it must preserve the query and bound schedule evidence.

Propose a candidate `ArrivalByAssessment` with a found itinerary, no feasible itinerary within a declared complete scope, schedule-level no-trip-in-scope, or unresolved search state. Bind each result to origin/destination stop IDs, cutoff and local time zone, service date(s), mode and transfer assumptions, static feed identity/version and coverage dates, `calendar`/`calendar_dates`, `stop_times` and `frequencies`, plus any realtime snapshot and timestamp. A found itinerary carries trip/stop sequence and arrival times. A negative carries its covered search scope and reason. Missing or stale coverage stays unresolved. At the existing `AccessibilityData` seam, pair status and the known/unresolved denominator must survive any projection into scores. P01/P02 cover the missing chain, P04/P08 cover status and time roles, P10 covers semantic adequacy, and P37 covers the publisher-supplied coverage predicate.

## Worked discriminator

Use one Monday service day with a weekday `service_id`. Tuesday has no active service. A trip leaves origin O at `24:10` and reaches transfer stop X at `24:35`. A second trip leaves X at `24:40` and reaches destination D at `24:55`. Both use the same transfer stop ID. For an arrival-by cutoff of Tuesday 01:00, a scheduled itinerary arrives at 00:55. A search keyed only to Tuesday's calendar returns zero trips and misses Monday's valid service-day continuation.

Change only the cutoff to Tuesday 00:50. Both scheduled trips remain present, but the itinerary misses the cutoff. This is a path-level negative. A neutral control changes only coordinate values while holding stop IDs and feed rows fixed. The timetable result stays fixed. This proposed experiment is unrun.

The acquisition cost is modest when an operator already publishes usable static GTFS. It rises with multiple operators, incomplete coverage dates, frequency service, transfer rules, and stale realtime feeds. `feed_info` coverage is publisher-supplied, so P37 requires that limitation to remain visible. PolicyOS may hold a candidate, time-scoped accessibility justification. The operator owns service truth. Missing required coverage calls for acquisition or a limited policy claim. Falsify this recommendation if a current production consumer already separates these cases, carries the complete service-date/feed boundary into its arrival-by result, and passes the cutoff and coordinate-neutral controls.
