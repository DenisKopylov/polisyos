# A Stage-Aware Reserve Interval for Overlapping Mutual-Aid Requests

## Decision

Can PolicyOS call a prospective mutual-aid mission candidate capacity-feasible at the current cutoff? The deciding quantity is serviceable and deployable units after current requests, within one resource type and time window.

## Confirmed local path

`ir/loading/portfolio.py::PortfolioResourcePool` carries a stock amount or per-period renewable amounts. `PortfolioResourceDemand` binds policy, owner, unit, and period. The pool docstring treats a source reference as candidate evidence. Authority remains external. `runtime/quality/design_search_portfolio.py::_computed_joint_comparison` labels a present plan `consumer_asserted`. The artifact persists and `read_joint_portfolio_comparison` reopens and recomputes it. The integration fixture in `tests/integration/runtime_quality/test_joint_portfolio_comparison.py` checks 50 units against demand 60, then changes capacity to 150 and expects `exceeded` and `fit`. The selected reader leaves request stage, currentness, permission, and cross-call overlap unresolved. `runtime/quality/joint_simulation_horizon.py` routes supported shared-resource couplings to simulation engines. Its module contract keeps simulation output separate from world evidence.

Prior work covers adjacent questions. `networks-02.md` distinguishes physical interconnection from authorized shared flow. `coordination-00.md` covers source-bound capacity. `archives-00.md` covers partial records and permission-censored retrieval. This note asks whether stage-censored, overlapping mutual-aid claims can yield a decision-sufficient interval without exposing unit rows.

## Operating evidence

FEMA’s 2017 NIMS doctrine separates preparedness inventory from incident tracking. Inventory can include owner, mutual-aid readiness, restrictions, and deployment constraints. “Available” means checked in and ready for assignment to an incident, while logistics tracks ordered resources not yet arrived. Check the adopting jurisdiction’s current procedure. [FEMA, *National Incident Management System*, pp. 10–11 and 91](https://www.fema.gov/sites/default/files/2020-07/fema_nims_doctrine-2017.pdf#page=20)

FEMA’s Resource Typing Library Tool defines common capability and minimum criteria without an actual-resource inventory. A type-matched count describes capability. A live availability receipt describes current deployable supply. [FEMA, *Resource Typing Library Tool*](https://preptoolkit.fema.gov/web/national-resource-hub/resource-typing)

NEMA’s Mission Ready Package guidance makes published capability visible for planning and says the assisting state and provider confirm availability at request time. Georgia’s 2026 EMAC manual gives its stages: availability and willingness, formal offer, negotiation, acceptance into a binding agreement, then deployment after both states approve. [NEMA, *Build a Mission Ready Package*](https://www.emacweb.org/index.php/learn/mission-ready-packages/), [Georgia EMAC Operations Manual, §§5.3.1–5.3.7](https://gema.georgia.gov/document/document/mutual-aid-emac-operations-2026/download#page=12)

Congress’s consent to EMAC places interstate assistance under participating-state authority and a declared emergency. State officials and providers retain authority to request, offer, accept, deploy, amend, and price missions. PolicyOS can compare a schedule and preserve its justification. [Public Law 104-321, Articles I–II](https://www.govinfo.gov/content/pkg/PLAW-104publ321/html/PLAW-104publ321.htm)

## Choice and minimal evidence

Summing per-call “available” quantities or treating published packages as reserve is cheap and uses the current calculation. It conflates listed, offered, accepted, deployed, and incident-local statuses. An aggregate from an authorized custodian after provider-side reconciliation takes one bounded review and keeps protected rows outside PolicyOS. Prefer it for a capacity claim that could change the candidate choice. Without a valid aggregate, retain the fallback.

For one homogeneous resource class, the sufficient result is a lower and upper bound on *distinct, serviceable, legally deployable units available to this mission by its cutoff*, after accepted obligations and active holds. Include type, unit, covered providers and requests, time cut, stage definitions, rule version, source provenance, purpose, and denominator. The custodian can match identifiers internally and return counts only. Unknown or censored stages widen the interval. Under P37, classify the basis as `recomputed` when derived from admitted records or `independently_reconciled` when an authorized reviewer checks protected records. A `consumer_asserted`, `institutionally_supplied`, or `not_established` basis remains limited or fails closed. Heterogeneous capability or staggered demand needs one interval per type and time slice.

Reuse `PortfolioResourcePlan` and its persisted joint comparison to test endpoints. For demand `d`, lower bound `L >= d` supports feasibility for this candidate schedule. If upper bound `U < d`, capacity is insufficient. If `L < d <= U`, retain a conditional candidate and compare a smaller fallback. Dispatch authority stays with the institution.

## Distinguishing example

In a synthetic exercise, a provider has eight serviceable, type-compatible portable-power units at 10:00. Three are committed under accepted agreements that remain active. Two unresolved offers may hold zero to three additional distinct units because stage and overlap are hidden from the analyst. Residual capacity is `8 - 3 - [0, 3] = [2, 5]`. A new candidate needs four units, so the interval straddles the threshold. If an authorized reviewer confirms one distinct unit is held, the interval narrows to `[4, 4]`. If three are held, it becomes `[2, 2]`. Capacity changes while independent simulation and legal findings stay fixed.

A proposed replay compares synthetic call sets with identical per-call counts but different accepted stages and overlap. Keep unit identifiers private. The reconciled aggregate should differ exactly when those facts change the threshold result. Remove the reconciliation while keeping scenario values fixed. The fresh joint reader should lose its capacity basis. A claim on an unrelated resource pool is a negative control and must leave this result unchanged. These replays are proposed and unrun. Drop the extension if existing readers already consume equivalent current, independently reconciled bounds, or if authorized aggregates cannot be shared with the intended audience.

Use the authorized request budget as cost ceiling and the current mission estimate as input. No quote or commitment is supplied. The smallest next step is aggregate review plus existing joint-plan readback.

Pattern pass. P02/P35 require all shared claims to reach the common limit. P04/P08 preserve stage and time semantics. P05 preserves authority. P10/P37/P38 require semantic adequacy, evidence classification, and a removal control. This joint consumer has `bridge_missing` from source to consumer and `verification_missing` at the capacity basis.
