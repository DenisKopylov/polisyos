# A capacity witness can survive a failed forecast without authorizing action

## Decision

Preserve an independent physical-feasibility result only when current resource capacity and action mapping are verified. Keep performance, feasibility, and warrant to act separate. If either input is missing, retain the menu as unresolved. A forecast loss ceiling is not physical capacity.

## Confirmed local path

In `runtime/quality/conditional_model_decision.py`, `DecisionStratum.hard_loss_ceiling` is a per-group probability. `_branches` turns it into a `ConstraintSpec` and passes that same generated constraint as required and attached to `check_measured_hard_bound`. This filters model-predicted group losses against the request value. It does not read a resource inventory or an action-to-resource binding.

When an eligible observation contradicts every branch, `_recompute` has no remaining branches. It rebuilds them with an empty signal set, then calculates `conditional_options` from their forecast losses. The result adds `none_of_the_candidate_models_explains_the_signal` and stays contested for multiple models, but the rebuilt branch rows are no longer marked refuted. `read_conditional_model_decision` derives newly incompatible models from those final rows, so it cannot surface this all-refuted result as newly incompatible. The all-branches-refuted semantic test is `semantic_test_missing`.

The nearest resource and constraint reader is `runtime/quality/policy_target_reachability.py::read_policy_target`. It reopens selected Foundry runs, checks frame constraints, and compares each program’s `capacity_required`, `delivery_days`, `channel`, and `spend` with `PolicyTargetRequest.limits`. It can return `witnessed_reachable` or `unreachable_on_frozen_space`. Yet limits and action fields are request values, not a current external capacity receipt and independently verified action-demand mapping. Its outcome basis marks slot selection `consumer_asserted` and event equivalence `not_established`. This is a useful replay pattern, but its claims remain on the frozen menu and declared inputs.

For the conditional reader, the current-capacity receipt producer is `producer_missing`. In the nearest route, the decisive capacity predicate is `consumer_asserted` under P37. Relevant patterns are P04, P05, P08, P10, P21, P37, and P38.

## Claim boundary

A positive witness can support “this named action fits this resource’s admitted capacity in this place and valid interval under this mapping.” A negative cut can support “no action in this completely enumerated menu fits.” One failed option is not a menu-wide cut when the menu is incomplete. A missing receipt or mapping leaves feasibility unresolved.

None of these results establishes performance, effectiveness, or authority to act. The conditional reader marks legal authority and mandate unestablished, limits itself to candidate analysis, and blocks publication. A physical result should carry resource owner, unit, place, valid interval, receipt/transaction time, action identity, demand, and constraint edition. The consumer should show the witness or cut beside the contradicted branch status, with performance and authority dispositions separate.

## External evidence

I read the FERC-NERC staff report’s operational timeline and black-start section directly. It describes ERCOT balancing load against remaining generation and neighboring systems reaching import transmission limits in February 2021. Six of 28 ERCOT black-start units were unavailable or derated at about 1:45 a.m. on February 15. Over the event, 1,418 MW of 1,711 MW experienced outage, derate, or failure to start. This historical Texas case cannot establish current capacity elsewhere. [FERC-NERC 2021 report, operational timeline](https://www.ferc.gov/sites/default/files/2021-12/Cold%20Weather%20Report_%202021_120821.pdf#page=128) · [Black-start availability](https://www.ferc.gov/sites/default/files/2021-12/Cold%20Weather%20Report_%202021_120821.pdf#page=237)

I read NERC’s 2025 assessment summary directly. It says ERCOT and PJM revised forecasts after its data window, including delay or non-materialization of some large-load projects. That planning forecast is time-bounded, not live dispatch availability. [NERC 2025 Long-Term Reliability Assessment](https://www.nerc.com/globalassets/our-work/assessments/nerc_ltra_2025.pdf#page=9)

NASA’s glossary defines resource requirements with quantities and times, and connects allocated functions and performance to the physical system. Its Systems Engineering Handbook requires enabling resources to be available for verification. These are engineering guidance, not policy authority or evidence about a real operator’s capacity. [NASA glossary](https://www.nasa.gov/reference/appendix-b-glossary/) · [NASA Systems Engineering Handbook, product realization](https://www.nasa.gov/reference/5-0-product-realization/)

Gurobi’s reference manual describes Farkas certificates for infeasibility of the exact linear constraints and bounds supplied to a solver. Its IIS guidance finds an irreducible conflicting subset, not necessarily the minimum-cardinality one. Neither establishes the truth of the action map or capacity input. [Farkas certificates](https://docs.gurobi.com/projects/optimizer/en/current/reference/attributes/constraintlinear.html) · [IIS explanation](https://support.gurobi.com/hc/en-us/articles/360041448572-How-does-Gurobi-compute-the-IIS-for-infeasible-models)

## Mixed case and discriminator

Illustrative values only. Two branches predict loss of 0.10 and 0.16 against a shared 0.20 ceiling. A complete matched capture is 0.28, contradicting both. An independently reconciled resource record says six crew-hours are available from 09:00 to 13:00. A bound action map assigns four hours to A, giving A a physical feasibility witness. B needs five hours but has no verified mapping or reservation, so feasibility is unknown. C maps to seven hours and fails the six-hour limit. If 0.20 is independently authorized as a performance rule, 0.28 still fails it. Physical feasibility neither cures that failure nor warrants action.

Compare this witness/cut with using the shared forecast ceiling and with retaining all options without a feasibility claim. The ceiling route gives no reliable physical answer after both forecasts are contradicted. The no-claim route is right when evidence is absent but drops A’s scoped witness. Recommend separate feasibility, with no claim as fallback.

A distinguishing replay keeps the forecast contradiction fixed and checks A at 4/6 hours, B without its mapping, and C at 7/6. Removing A’s receipt or mapping must make its feasibility unresolved. Reducing capacity from six to three must make A fail. Changing only the forecast signal must not change physical dispositions. If the current reader already preserves these states and refuses to project contradicted preferences, the extension is unnecessary. Product replay remains unrun.
