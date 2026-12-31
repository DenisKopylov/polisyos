# Agenda 03 — A route can cross an eligibility boundary

## Decision

For the next ferry-disruption funding round, decide whether the impact frame should separately record route-linked effects on terminal communities and supply-chain organisations that are outside the grant eligibility map. Recommend a small, evidence-bound spillover diagnostic attached to the existing decision frame. Keep eligibility and grant authority with the Scottish Government and Highlands and Islands Enterprise (HIE).

## Observed case

Section 8 of the [Islands (Scotland) Act 2018](https://www.legislation.gov.uk/asp/2018/12/section/8) requires a relevant authority to assess a policy when, in its opinion, island impacts are likely to differ significantly from effects on other communities. The duty applies during development, delivery and redevelopment. Scotland’s 2026–27 Islands Resilience Fund is a concrete decision. The £3 million phase is delivered by HIE on the Scottish Government’s behalf. The assessment says stakeholder engagement identified some mainland port communities and island areas whose organisations believe they were adversely affected but may sit outside the criteria. It expects indirect effects through jobs, local services and supply chains. ([IRF impact assessment, data and affected groups](https://www.gov.scot/publications/island-resilience-fund-2026-27-island-communities-impact-assessment/pages/2/), [assessment](https://www.gov.scot/publications/island-resilience-fund-2026-27-island-communities-impact-assessment/pages/5/))

The four units differ:

| Unit | What the published process establishes |
| --- | --- |
| Intervention jurisdiction | Scottish Government sets the fund and policy scope. HIE’s board agrees awards with government. |
| Delivery unit | HIE administers grants to individual organisations. |
| Eligible denominator | Organisations at a listed island address, in selected sectors, meeting turnover, employee-location and trading-date criteria. The public criteria do not state the total eligible pool. |
| Effect and spillover unit | Island economies and connected transport, labour and supply-chain communities. The assessment records stakeholder claims about mainland ports but does not name or quantify them. |

The [HIE criteria](https://www.hie.co.uk/support/browse-all-support-services/islands-resilience-fund/) include eligible islands and sectors, at least 50% turnover from eligible activity there, more than half of staff based there, and a £15,000 turnover floor.

Evidence is mixed in reach. The earlier £4.4 million fund supported 444 businesses on 19 islands. SQW’s beneficiary survey (n=118) reports 78% improved resilience and 62% jobs and turnover safeguarded. Its high-level estimate is 666 net jobs and £5.9 million turnover. The evaluation also flags restrictive island, sector and turnover criteria. This is recipient evidence, not a measure of harms to ports or firms that never applied. ([SQW evaluation](https://www.sqw.co.uk/insights-and-publications/IBRF_Evaluation))

Timing limits the case. The Scottish Government announced the phase on 10 August; applications opened on 17 August; the ICIA was published on 31 August. HIE’s 12 November update says HIE and government had agreed awards. The assessment follows the political commitment and application opening and predates that public update. These pages do not state when the criteria were fixed. This is a recognised but unquantified boundary risk, not a pre-launch assessment. ([announcement](https://www.gov.scot/news/strengthening-islands-resilience/), [HIE fund timeline and award update](https://www.hie.co.uk/support/browse-all-support-services/islands-resilience-fund/))

## Nearest PolicyOS path

`ProblemFrame` in `policy-engine/src/polisyos/ir/governance/problem_frame.py` carries objectives, constraints and stakeholders. `TargetPopulationSpec` in `policy-engine/src/polisyos/scientist/policy_design/schema.py` carries one population ID, a geography string and eligibility tags. `PolicySlice` in `current_policy_inputs.py` combines district, group and channel. `PolicyPopulation` gives each case one slice, while `PolicyMeasurement` distinguishes registered-case completion from source-population coverage. `compare_current_policy` and `read_current_policy_comparison` expose exact counts and lower-bound states for that declared population. These are useful denominator owners, but the inspected types do not link a disrupted route edge to a second effect geography.

`verify_measured_decision_framing` reopens the selected frame and checks stakeholder IDs, population refs, measurements and time. It catches drift after selection. The P19 `SYSTEM.subject_granularity` route can return `reframe` after an aggregation finding exists. Neither path produces an upstream hypothesis for an excluded port. Extend the existing framing owner with that evidence input, not a parallel population contract. The route-to-effect producer and bridge are `producer_missing` and `bridge_missing` here. A route-specific reader, visible row and removal-sensitive test remain `consumer_missing`, `surface_missing` and `semantic_test_missing`.

## Proposal and discriminator

Show four separate rows beside the selected frame: jurisdiction, delivery, eligibility, and observed effect reach. When a cited route touches an excluded community, show the route, evidence date, affected outcome and reason it remains outside grant eligibility. Offer `include in impact analysis`, `mark evidence unavailable`, and `request an authorised scope review`. Scope review stays a candidate and cannot change eligibility or awards. Use text labels, keyboard operation and no motion.

For a synthetic pair, hold the HIE denominator fixed. In one arm, attach a partly stale ferry record and one route-linked port organisation with incomplete loss evidence. Expected output is a limited spillover candidate, not zero impact or new eligibility. In the control, attach an unrelated community with no route link; the frame should not reopen. Remove the route evidence and the candidate should return to unavailable. If no plausible route-linked input changes the next investigation or policy-owner decision, keep the simpler frame. An effect that changes the chosen mitigation or fund scope is a reason to ask the authorised owner for a new mandate.

## Pattern pass

P10 and P19 guard semantic and aggregation scope. P35 requires a named complete denominator. P08 separates disruption, application and decision times. P14 prevents recipient evidence from being counted as independent corroboration. P05 and P22 keep boundary and mandate authority with institutions. The recommendation is falsified if the existing consumer already exposes the same route-linked limitation under mixed evidence, or if every feasible port-effect estimate leaves the next authorised action unchanged.
