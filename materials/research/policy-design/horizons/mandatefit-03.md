# German coal bids and statutory orders change different capacity on different dates

Compare plant-level market capacity and grid-reserve capability by operating period. A 2023 award is not immediate unavailability, and MW capacity is not dispatched MWh. Actual period output remains unverified.

## Verified 2023 record and statutory substitution

The seventh and final KVBG auction was announced on 23 March 2023; bids were due 1 June. BNetzA published awards on 25 August, deemed public on 1 September under §24. The target date was 1 April 2026, not 2023. Six plants received awards:

| Plant | Awarded quantity (MW net nominal capacity) |
| --- | ---: |
| GKH-1 | 136.000 |
| Heizkraftwerk Oberkirch | 18.500 |
| BNA 1500 – Dampfsammelschienenblock | 37.331 |
| Block 6 Merkenich | 75.300 |
| HKW Schöneweide | 9.500 |
| KWK Kohlekessel | 3.000 |

The awards total 279.631 MW against 541.982 MW auction volume. Bid prices ranged from €45,000 to €85,200/MW, below the €89,000 ceiling. These net nominal capacity quantities do not establish actual generation. BNetzA’s 25 August press release says plants could remain market-active until the 2 March 2026 coal-firing ban. The round’s target year was 2026; the KVBG’s overall endpoint is 2038 at the latest. [BNetzA round 7 notice and awards](https://www.bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/Kohleausstieg/BeendeteAusschreibungen/Juni2023/artikel.html) · [BNetzA final-auction release](https://www.bundesnetzagentur.de/SharedDocs/Pressemitteilungen/DE/2023/20230825_Kohle.html) · [KVBG](https://www.gesetze-im-internet.de/kvbg/BJNR181810020.html)

The observed shortfall is 541.982 − 279.631 = 262.351 MW. BNetzA applied it to HLB7 at 777.520 MW net nominal capacity, without compensation. The age-ranked process selects whole eligible units until their capacity first exceeds the reduction amount, so HLB7 exceeds this gap by 515.169 MW. A zero-award hypothetical leaves the full 541.982 MW for statutory treatment and requires a fresh age-ranked selection; HLB7 is the observed selection only for the actual shortfall. Zero awards were not observed in 2023. [BNetzA statutory-reduction process and exact order table](https://www.bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/Kohleausstieg/GesetzlicheReduzierung/artikel.html)

## Market exit and reserve are separate states

The 2023 award date does not itself remove 279.631 MW from the market. BNetzA’s statutory table records HLB7’s order date as 25 August 2023 and effective year as 2026 under a 30-month rule, but its public summary does not give the controlling service date or operating hour. Do not reuse the award’s 1 September public-notice date for the separate statutory order.

A separate grid decision followed. On 26 February 2026 BNetzA approved HLB7’s system-relevance designation until HLB8 is securely commissioned, no later than 31 March 2031. EnBW’s 26 February release announced that HLB7 would enter network reserve on 1 March at a rounded 778 MW, leave the electricity market and be available on transmission-operator request. This is a forward-looking operator statement, not post-1 March confirmation or dispatch. BNetzA’s exact 777.520 MW rounds to 778 MW. Reserve status does not restore ordinary market sales or establish period-by-period output. [BNetzA HLB7 system-relevance decision](https://bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/Versorgungssicherheit/Erzeugungskapazitaeten/Systemrelevante_KW/_DL/TransnetBW26022026Heilbronn.pdf?__blob=publicationFile&v=3) · [EnBW HLB7 reserve notice](https://www.enbw.com/presse/steinkohlekraftwerk-heilbronn-netzreserve.html) · [EnWG §§13b and 13d](https://www.gesetze-im-internet.de/enwg_2005/__13d.html)

## Closest runtime path and distinguishing replay

`policy_trajectory.py::_transition` switches only when `_legal_status` replays an exact legal-applicability artifact matching action, policy edition, requirement, scope, known-at time and effective date, with admissible/effective status, verified competence and act refs. `read_legal_action_applicability` recomputes the persisted result; `read_policy_trajectory` limits authority to local candidate comparison. Its daily calendar models delivery slots, not generation or grid adequacy. `design_search_portfolio.py::_computed_joint_comparison` treats a declared resource plan as `consumer_asserted` and excludes multi-period capacity feasibility. The German source-to-period market/reserve/dispatch bridge is `bridge_missing` on this inspected path.

One approach subtracts bid and ordered MW from 2023 onward. The other keeps award, statutory order, legal ban, reserve binding and dispatch separate by period. Reuse the candidate trajectory and legal-source checks for the latter. Reviewer output should show plant, authority, evidence/effective dates, unit and whether a value means market permission, grid capability or observed generation. Institutions retain these decisions; PolicyOS compares conditional effects.

A distinguishing replay holds the six awards and 262.351 MW gap fixed and compares 28 February, 1 March and 2 March 2026. Removing only HLB7 reserve-binding evidence should leave the six award bans unchanged and make HLB7 grid capability unestablished. An unrelated coal-price or reporting-date update is an invariant control. Removing an award record should yield an unresolved candidate, not inferred physical unavailability. Existing `test_selected_trajectory_has_a_qualified_future_only_switch` checks absent or wrong-scope legal evidence preserves the incumbent; I read it but ran no test, replay or dispatch experiment.

Pattern pass: P04/P05/P07/P08/P10/P21/P37/P38. Avoid status, authority-time and capacity-proxy collapse by binding each measure to its source and period, and limiting claims when evidence is missing. Falsify the proposal if removing reserve evidence leaves HLB7 counted as reserve, or if the reserve record moves the six award dates. Rounded press totals (about 280 and 262 MW) reconcile to exact figures. No product test or policy experiment was run.

For each operating period, what evidence is enough for a planner to count a unit as unavailable for electricity-market supply, unavailable for grid service, or actually dispatched?
