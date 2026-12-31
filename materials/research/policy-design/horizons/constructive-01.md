# Open the successor service window at a bounded seam

**Decision.** Should the next service unit open capacity early for a new eligible cohort that arrives before the current unit closes? It schedules the successor cohort against shared capacity. It does not carry forward a prior cohort’s duty, change a future rule to influence current behavior, or end an intervention. The overlap is a candidate for comparison, not an execution or authority decision.

## What the AdaCAD mechanism does

AdaCAD’s `tile` operation repeats a draft along warp and weft with repeat counts, horizontal or vertical brick mode, and an offset. I read `perform` in the versioned 5.1.7 source. It fills the repeated draft, then shifts rows or columns by `floor(offset / 100 * input dimension)` per repeat. The docs call offset a fraction `1/x`, while the source treats it as a percentage. Its example is a visual drafting aid, not a seam-validity test. The CHI 2023 paper evaluates design notation and collaboration, not policy outcomes or textile-to-policy transfer. [AdaCAD tile documentation](https://docs.adacad.org/docs/reference/operations/cloth/tile/), [AdaCAD 5.1.7 `tile.ts`](https://github.com/UnstableDesign/AdaCAD/blob/5.1.7/packages/adacad-drafting-lib/src/operations/tile/tile.ts), [AdaCAD operation/dataflow guide](https://docs.adacad.org/docs/reference/glossary/operation/), [Devendorf et al., CHI 2023](https://doi.org/10.1145/3544548.3581571).

## Dated program path and the existing comparison

CMS’s March 2022 unwinding guidance distributed renewals across a 12-month initiation period, with two additional months to complete pending actions. It allowed population-based, time-based, hybrid, and state-developed prioritization, and noted seasonal workload and staffing variation. The later metrics guide says initiation and due-month counts can describe different cohorts because processing takes several months. This is a dated program schedule, not evidence that overlap improves coverage. [CMS State Health Official Letter #22-001, pp. 16–18](https://www.medicaid.gov/federal-policy-guidance/downloads/sho22001.pdf#page=17), [CMS unwinding metrics definitions](https://www.medicaid.gov/sites/default/files/2023-09/data-sources-and-definitions-sep2023.pdf).

In this checkout, `runtime/quality/policy_delivery_incidence.py::_basis` binds cohorts and requires complete contiguous capacity calendars per channel. `_allocate` carries same-channel queues and aggregates shared operator pools by period. `execute_policy_delivery_incidence` persists the basis; `read_policy_delivery_incidence` recomputes group and cash projections. The integration test `test_persisted_delivery_incidence_reconciles_shared_operator_pool_once` exercises shared capacity and a queue across periods. Different channels can overlap, but each group’s route is fixed per option. A capacity-only overlap is representable. A person switching channels would need a `bridge_missing` contract and independent verification. The seam editor itself is `surface_missing`.

## One deciding replay

Hold the ten-person roster, eligibility rule, arrival, registration, assignment dates, service window, routes, and operator capacity fixed. Group A has six people assigned on 1 June to channel A. Group B has four different people eligible and assigned on 15 June to channel B. B’s service window is 14 days. A has four slots in each June period. The pool has 4, 6, and 4 operator minutes in `[1 June, 15 June)`, `[15 June, 1 July)`, and `[1 July, 16 July)` respectively. Each delivery costs one operator minute.

| Option | Channel B, 15 June–1 July | Result at the seam |
| --- | ---: | --- |
| Serial | 0 slots in `[15 June, 1 July)` | A serves four on 1 June and two on 15 June. B waits until 1 July, 16 days after assignment, and misses its window. |
| Bounded overlap | 4 slots in `[15 June, 1 July)` | A’s remaining two and B’s four use the six-slot pool on 15 June. B waits 0 days and A’s six-person result is unchanged. |

These are synthetic dates and capacity declarations. They fit a per-channel complete calendar with the same named periods in both options. The only changed field is B’s capacity before the seam closes. The institution must supply evidence that those slots and the early start are authorized and funded. The readback can establish only a local scenario comparison.

The rival is a serialized schedule with risk- or age-based queue priority, or a short overtime tranche after a queue appears. It may be cheaper when arrivals are rare or staff capacity is saturated. A seam edit earns a place only if a cold read shows the 14-day B outcome changes under fixed cohort membership and the pool stays within six slots. Group A is the negative control: its queue and delivery outcome must be invariant. For a second negative control, keep all four B participants but set their assignment date to 1 July in both options. Compare service and queue outputs only, since capacity coordinates remain intentionally different. Both groups should then have the same delivery outcomes. If A changes, or the primary result depends on changed eligibility, staffing, or assignment dates, the replay does not isolate the seam.

## Surface and pattern pass

Show both units, group queues, and shared pool in one date-aligned view. Let the analyst set overlap, save a variant, and reopen the serial version. Pair the visual seam with keyboard-accessible date and duration fields and a readable table. Label declared capacity `local candidate scenario` until confirmed. No animation is needed. A full case-management timeline adds ownership beyond this choice.

Pattern pass: P02 reuses the persisted comparison; P04/P05 scope status and authority; P08 separates eligibility, assignment, capacity, and observation times; P10 requires a group-level result; P14 does not count CMS and state submissions as independent outcomes; P35 requires the complete cohort denominator; P37 keeps capacity institutionally supplied until reconciled. A new seam UI remains `surface_missing` and `semantic_test_missing` until a persisted replay and removal control distinguish the choice. No proposed replay or UI was run or built. Add the handoff verifier before any person can switch channels. Retain the existing path if its capacity read already makes the choice clear.
