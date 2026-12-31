# Reusing a solved game after its rule changes

## Decision

Recompiling every rule version catches material changes but repeats work for a mere unit recoding. Reusing by player and action labels is cheap but can carry a wrong cohort or expected payoff. Use a scoped proof that the relevant best-response property is invariant. Otherwise produce a new rule-bound payoff table and solve again. Bind players, feasible histories, time scope, solution concept, and any result-changing selection rule.

## Dated institutional case

The FCC’s Affordable Connectivity Program wind-down supplies a concrete transition. The January 11, 2024 order set a final enrollment day of February 7 and a freeze from February 8. Households already enrolled at the freeze could remain under program rules through its final service month. The order still described April as a projection for the final fully funded month. The February 6 reminder also says de-enrolled households could not reapply during the freeze. ([FCC DA 24-23, wind-down order and timeline](https://docs.fcc.gov/public/attachments/DA-24-23A1_Rcd.pdf#page=15), [FCC DA 24-103](https://docs.fcc.gov/public/attachments/DA-24-103A1.pdf#page=1))

On March 4, the FCC confirmed April as the last fully funded service month. Providers could elect to pass on a reduced, pro-rata May benefit to households that opted in to continue service, with no ACP benefit after May. These records establish the program rule and its dated scope. They do not identify household or provider private preferences or actual strategic responses. Enrollment status, announcement time, and service month therefore need separate bindings. ([FCC DA 24-195](https://docs.fcc.gov/public/attachments/da-24-195A1.pdf#page=1))

## Existing PolicyOS path

`FiniteStrategicPayoffTable` in `ir/analytics/strategic.py` requires a dense payoff for every declared profile. `StrategicSCM` stores a `policy_rule_ref` and utility references. In `scientist/nodes/builtins/c6c_runtime_support.py::persist_runtime_strategic_artifacts`, the runtime reads those supplied tables, compares their action spaces and payoff values with the referenced tables, persists them under the current input profile, and calls `foundry/methods/catalog/causal/strategic.py::solve_strategic_response`. It does not derive a new payoff table from a changed rule artifact on this route. That rule-to-payoff handoff is `bridge_missing`.

The solver exposes equilibrium profiles and selection dependence. `StrategicResponsePass.validate` sends non-deterministic selection to review or warning, and `decision_packet/strategic_sections.py::_build_strategic_section` projects the persisted result for review. The typed descriptor includes mixed Nash, but the finite runtime path currently sends unsupported solution concepts to `research_gated_equilibrium_concept`. Its Stackelberg path has separate follower tie dependence. The relevant local regression is `tests/unit/foundry/methods/catalog/causal/test_strategic.py::test_stackelberg_solver_selects_expected_leader_optimum`. I read the implementation and test; I did not run it.

## Remap boundary

For pure best replies, a strictly increasing transform of each player’s payoff preserves that player’s ranking at every fixed opponent profile, provided the feasible actions and histories are unchanged. It preserves existing ties. For expected-payoff lotteries, arbitrary monotone transforms do not suffice. Von Neumann and Morgenstern’s utility treatment distinguishes ordinal ranking from the extra structure needed to compare lotteries; expected-utility representations are invariant under positive affine transformations. In Nashpy v0.0.43, `Game.support_enumeration` solves indifference conditions, and its paired unit test checks exact mixed profiles in bimatrix games. ([von Neumann and Morgenstern, *Theory of Games and Economic Behavior*, utility chapter](https://lygeros.org/wp-content/uploads/advice/Theory_of_games_and_economics_behavior_vNM.pdf#page=47), [Nashpy source](https://github.com/drvinceknight/Nashpy/blob/v0.0.43/src/nashpy/game.py#L1365-L1407), [Nashpy test](https://github.com/drvinceknight/Nashpy/blob/v0.0.43/tests/unit/test_game.py#L1846-L1898))

For a Stackelberg game, preserving the follower’s pure best-response set is necessary but does not by itself establish the same leader continuation when a tie can be selected differently. If a chance or mixed continuation enters expected payoffs, the affine condition applies there too. A remap certificate must bind the exact rule versions and service period, identical feasible histories and action spaces, each player’s transformation class, and the unchanged solution and tie semantics. Missing or uncertain premises call for a new solve or a limited conditional result.

## Numerical witness and deciding replay

This invented provider/household payoff table checks the rule and is not an ACP estimate. Under an old regime, payoffs `(provider, household)` are continue/keep `(2,4)`, continue/drop `(-1,0)`, exit/keep `(0,-2)`, and exit/drop `(0,0)`. The old game has two pure profiles, continue/keep and exit/drop. Change only the household payoff for continue/keep to `-1` in the new regime. That revision removes continue/keep, leaving exit/drop. Since the old and new payoff tables do not preserve that household’s ordering, ordinal remapping is rejected.

A separate lottery control has a half chance of utility 0 or 6 against a sure 3. Expected utility is 3 either way. Under `f(u)=u²`, expected utilities become 18 and 9, breaking the tie. Under `g(u)=2u+5`, both are 11, preserving it. This distinguishes pure ordinal reuse from expected-payoff reuse.

Replay the same enrolled cohort on the as-issued January rule and on the March-confirmed service-month rule. The February 7 enrollment cutoff, current enrollment, provider’s May continuation choice, household opt-in, bill, and service month are required inputs. Keep the January case’s result unchanged when replayed with its original knowledge cut. Removing the March notice should leave future full funding unresolved and limit the new comparison. A rule-agnostic cache that returns the old profile in that case fails the probe. A fresh table producer and solve that match the remap result across all profiles and the applicable chance or tie cases would falsify the need for a separate remap capability.

## Pattern pass

P07 and P08 govern exact rule replay and distinct knowledge and service times. P20 governs authorized objective and public value weights. P22 also applies if a goal or weight needs mandate or participation authority. P24, P37, and P38 cover changed incentives, unresolved deciding predicates, and any proxy for actual correspondence preservation. The FCC retains authority over the program rule and reimbursement. PolicyOS can assess only a version-bound strategic comparison supported by resolved payoffs; the synthetic witness supplies no promotion or publication finding.
