# In-motion resource use can invalidate disjoint appointments

**Decision.** When should a PolicyOS service package show that one vehicle or route resource stays occupied between two site appointments, even though appointment rows do not overlap? Reuse the package and handoff chain. Add route-occupation evidence where it could change feasibility. Missing, stale, or unresolved path evidence keeps the claim limited. This is candidate research.

## Confirmed observations

OSRD’s space-time graph puts time horizontally and route distance vertically. Lines show train movement, horizontal plates show stops, and solid rectangles show reserved track blocks. [OSRD running-time calculation](https://osrd.fr/en/docs/explanation/running_time_calculation/)

OSRD plans rail infrastructure and timetables for operations and short-term capacity. Its work-in-progress conflict design models time-bounded zone, switch, and platform requirements. It says route overlaps are unsupported, so claims remain model- and version-bound. [OSRD use cases](https://osrd.fr/en/about/use-case/) · [OSRD conflict-detection design](https://osrd.fr/en/docs/reference/design-docs/conflict-detection/)

At pinned OSRD commit `3f6826e`, `train_schedule.rs::project_path` projects valid schedules onto track-section ranges and returns space-time curves. It omits schedules with failed pathfinding or simulation. The narrower `track_occupancy` endpoint computes operational-point occupancy from arrival and dwell time, with track-reference or pathfinding support. Its matching `find_track_occupancy_for_operational_point` tests return no occupancy when arrival or track evidence is missing. STDCM notes conflicts can begin before their end is known and may require path lookahead. An empty projection does not establish a clear path. [OSRD train-schedule source](https://github.com/OpenRailAssociation/osrd/blob/3f6826e3a08fe326dd6e22f7f950a4c455dc0c6e/editoast/src/views/timetable/train_schedule.rs#L3233-L3372) · [OSRD track-occupancy function and tests](https://github.com/OpenRailAssociation/osrd/blob/3f6826e3a08fe326dd6e22f7f950a4c455dc0c6e/editoast/src/views/timetable/track_occupancy.rs#L1490-L1944) · [OSRD incremental conflict detection](https://osrd.fr/en/docs/reference/design-docs/stdcm/pathfinding_module/conflict_detection/)

PolicyOS’ `PolicyPackageRequest` binds exact search and capacity refs plus `as_of` and `known_at`. `_capacity` selects one case, district, channel, and date bucket. `_arm` compares completed service slots with the declared limit. `PolicyDeliveryCapacity` supports operator minutes per delivery but has no site, vehicle, path, or travel interval. `InterventionSpec.schedule` is step-indexed; `TemporalInterventionSequence` records activation dates; `execution_handoff.py::_project` checks prerequisites, planned days, and instruction windows. The existing `test_fresh_package_review_binds_capacity_hidden_orders_and_executable_residue` reads back 40 slots per singleton, 80 per pair, and 120 for the full package. That proves aggregate capacity and order. The scoped route capability labels are `bridge_missing` and `semantic_test_missing`, with no repository-wide absence claim. Pattern pass P02/P04/P05/P08/P10/P13/P21/P27/P29/P38.

## Supported UI comparison

A report reader opens the run report and reviews the candidate-capacity case. In `policy-engine/apps/runtime-dashboard/src/features/runs/routes/RunReportPage.tsx:144::CaseRecordSection`, that case mounts `policy-engine/apps/runtime-dashboard/src/features/runs/components/CandidateCapacity.tsx:121::CandidateCapacity`. Selected and alternative trajectories appear by period; measured and assumed counts stay visible alongside unestablished equation derivation and source currentness. This run-paper projection is separate from the direct UI for `policy_package.py::_capacity`, `PolicyDeliveryCapacity`, and execution handoff.

`policy-engine/apps/runtime-dashboard/src/features/runs/api/useRunPaper.ts:16::CapacityTrajectory` contains a candidate, intervention values, engine, and modeled period values. It shows overall and protected values by period. It has no resource ID, ordered site path, route segment, departure or arrival timestamp, travel interval, or turnaround field. It cannot show that `V-1` is still moving from 09:20 to 09:50. Reuse the per-period table and explicit measurement-basis limitation as a display precedent for a distinct package readback consumer.

## Exact discriminator and interaction

Use one local-time day and one vehicle, `V-1`. North Clinic is booked 09:00–09:20. A source-bound route takes 30 minutes to South, occupying the van 09:20–09:50. South Clinic is booked 09:40–10:00. The appointments do not overlap, but the second starts ten minutes before arrival. Under these inputs the package is infeasible.

| Resource | Event | Place or path | Interval |
| --- | --- | --- | --- |
| `V-1` | Appointment | North Clinic | 09:00–09:20 |
| `V-1` | In motion | North → South | 09:20–09:50 |
| `V-1` | Appointment | South Clinic | 09:40–10:00 |

Move the second visit to 09:50–10:10 as the first control. That boundary assumes half-open occupation `[09:20,09:50)` and zero extra turnaround or repositioning. If a buffer is required, move it past that buffer. This wall-clock assumption is independent of Trinity `ScheduleSpec`, whose step endpoints are inclusive. The second control assigns the 09:40 visit to independent `V-2`. Both controls should clear while other inputs stay fixed. Missing or stale route evidence says `transit not established` and limits the candidate instead of treating travel as zero.

Show one row per resource, with time horizontally and place or path position. Appointment windows are endpoint bars; travel is a continuous span with source revision and `known_at`. Opening it reveals origin, destination, duration basis, and shared route segments. Bind the service and resource, ordered path, scenario day and time zone, interval, rule and source versions, `as_of`, and `known_at`. The table above is the accessible equivalent. Keep rows keyboard-readable, use text and patterns for conflict, and require no motion. A newer route record creates a new package read while the old result remains inspectable; stale or missing evidence limits current status.

Keep endpoint-only schedules when travel is outside the package’s decision scope. Otherwise, add a typed, source-bound route-occupation artifact to the existing capacity read and consumer. GTFS connects stop times to path shapes through `shape_dist_traveled`, useful for route identity and stop-to-shape alignment. The schedule standard does not establish a particular vehicle’s live position or dispatch. [GTFS Schedule Reference](https://gtfs.org/documentation/schedule/reference/)

PolicyOS can support a scoped planning claim when route and time evidence bind to the exact package, rule version, `as_of`, and `known_at`. Transit operators and infrastructure managers retain route, vehicle, and dispatch authority. A distinguishing experiment compares the fixture, both controls, and removed or stale route evidence through persisted package readback. It falsifies the recommendation if the first case still appears feasible, either control changes, or removal leaves the same positive claim. Experiment and tests were not run.
