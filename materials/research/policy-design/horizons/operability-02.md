# Travel and setup can break an aggregate same-resource fit

## Decision

When a package claims one public-service team or asset can cover several sites, should its capacity result include time between appointments? Include travel and measured handoff or setup when the decision depends on reusing that resource in a scheduled order. Keep service-slot capacity separate. The existing result supports aggregate service capacity only.

This adds public operating evidence and an order-sensitive discriminator to the route-occupation proposal in `materials/research/policy-design/horizons/workshop-04.md`.

## Confirmed PolicyOS path

`DeliveryCapacityBucket` and `PolicyDeliveryCapacity` define slots and optional operator-minute budgets in `policy-engine/src/polisyos/runtime/quality/policy_delivery_incidence.py:86` and `:141`. `persist_policy_delivery_capacity` at `:339` stores caller-declared capacity. `PolicyPackageRequest` at `policy-engine/src/polisyos/runtime/quality/policy_package.py:317` binds its ref, channel, `as_of`, and `known_at`. `execute_policy_package` at `:1280` persists the package receipt. `_capacity` at `:848` selects case, district, channel, and date. `_arm_reading` at `:1175` counts completed slots, and `read_policy_package` at `:1345` recomputes the persisted reading.

The integration test `policy-engine/tests/integration/runtime_quality/test_policy_package.py:282` asserts 40 slots per singleton, 80 per pair, and 120 for the full package against a limit of 100. That proves aggregate capacity and intervention composition. The records have no ordered sites, route-leg durations, assigned vehicle, travel interval, or setup interval. Route feasibility is `artifact_missing`, `bridge_missing`, and `semantic_test_missing` here. A route-specific package surface is `surface_missing` in the inspected path.

## Applied evidence and limits

A 2025 New York City Comptroller audit of school year 2023–24 found 8,524 reported “problem run” delays. The category includes too-long routes, too many stops, or inadequate time between schools. There were 8,496 delays across 400 of 5,487 CTS routes (7.3%) and 28 across 26 of 1,971 STS routes (1.3%). The service types differ, so this is not a general route comparison. DOE required dry runs near scheduled times, yet 19 vendors missed 1–55% of assigned routes and one skipped all 24. The audit found DOE had not ensured the route checks. These findings show a multi-stop schedule-fit problem. They do not yield pure travel-leg minutes because traffic and specialized loading, securement, and unloading also matter, and scheduled and actual times were missing for systemwide comparison. [NYC Comptroller audit, “Problem Runs” and “Dry Runs”](https://comptroller.nyc.gov/reports/audit-report-of-the-new-york-city-department-of-educations-oversight-of-its-contracted-bus-services/)

The Care and Social Services Inspectorate Wales reviewed domiciliary care from August 2015 through March 2016. In one provider survey item, 159 of 211 respondents (75%) said travel time was always sufficient between visits, and 41 (19%) said mostly. The report describes clustered rounds, route-planner estimates, and travel minutes allocated outside booked calls. One reablement example used about 10 minutes between calls, adjusted by area. These are provider perceptions and practices, not measured route-level fit. [CSSIW, “Above and Beyond” national domiciliary-care review (October 2016)](https://moderngov.denbighshire.gov.uk/documents/g5148/Public%20reports%20pack%20Wednesday%2023-Nov-2016%2009.30%20Governance%20and%20Audit%20Committee.pdf?LLL=0&T=10#page=127)

A 2015 Nashville public-school audit found that recorded routing mileage counted bus miles with students aboard. Deadhead mileage from park-outs, maintenance, fueling, and returns was unavailable, while the trip-mileage date range was unconfirmed. The audit could not quantify savings without route-level reconciliation and before/after analysis. [MNPS performance audit, transportation findings 8-L and 8-M](https://www.nashville.gov/sites/default/files/2025-10/MNPSPerformanceAudit20150210HighQuality.pdf#page=509)

Record identity and legal limits stay separate. Washington’s school-bus log rule identifies driver, vehicle, route, destinations, date, and signature, but lists no per-leg timestamps. UK DVSA standards separately address driver competence, driver hours, working time, and local route restrictions. That comparator is specific to the UK. [WAC 392-141-330](https://app.leg.wa.gov/wac/default.aspx?cite=392-141-330) · [DVSA PSV standards, sections 4.2 and 4.5](https://www.gov.uk/government/publications/dvsa-earned-recognition-vehicle-operator-standards/public-service-vehicle-psv-operator-standards-dvsa-earned-recognition)

## Options and recommendation

A fixed average travel allowance per delivery is cheap for broad scenarios. It hides route order and distance variation, so it cannot support a specific same-resource schedule claim.

A route-aware reading can reuse the capacity and package chain. Inputs are opaque site IDs, resource assignment, ordered service intervals, time-specific travel estimates, separate setup or turnaround intervals, source and rule versions, and valid and known times. Keep crew qualification, jurisdiction permissions and hours, travel, and queue waits separate. Qualification determines who can do the task. Jurisdiction and hours determine whether work is permitted in that window. Travel and setup determine occupancy between tasks. Queue wait is its own delay. Missing or stale route evidence leaves feasibility unestablished and limits the package reading.

Show one chronological row per shared crew and asset, with service and transition intervals. Opening a leg should expose its source and whether duration is observed or estimated. A keyboard-accessible table carries the same sequence without animation. PolicyOS can validate the scoped planning claim. The service provider keeps assignment, dispatch, and legal authority.

## Numerical discriminator

Use three synthetic visits of 15 service minutes each in a 75-minute resource window. Hold the team, vehicle, tasks, credential, jurisdiction window, and zero queue delay fixed. Let A→B take 8 minutes, B→C 7, A→C 33, and C→B 8.

| Ordered visits | Service | Travel | Total | Result |
| --- | ---: | ---: | ---: | --- |
| A→B→C | 45 | 15 | 60 | Fits |
| A→C→B | 45 | 41 | 86 | Exceeds by 11 |

Only order changes. With all sites co-located, both orders take 45 minutes and fit. These are constructed fixtures, not measured public-route times. A distinguishing semantic test would persist both orders and read them through the package consumer. A removed or stale leg must not become zero travel. The test was not run.

## Pattern pass and boundary

P02 and P21 cover the missing bridge from declared capacity to route feasibility. P08 separates event, valid, and knowledge times. P10 and P38 guard against treating service minutes as the full schedule property. P05 keeps a candidate planning claim away from dispatch authority. Reuse the existing package path only where route order can change the decision. Acceptance requires the persisted read to change when a binding route leg changes and degrade when a leg is removed or stale.

The practical consequence is that current `within_limit` means aggregate service capacity. Disconfirm this recommendation if there is no shared team or asset across sites, or if a current source-backed consumer already replays ordered transitions. No PolicyOS tests or operational trials were run.
