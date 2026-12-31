# When Can a Bid Class Preserve Unilateral Deviations?

## Decision

Should PolicyOS transfer an equilibrium from coarse bidder action classes to the original finite game? A model-conditional claim needs a game-level proof covering action fibers, legal unilateral deviations, and the output consumed by the policy decision.

## Observed checkout

`policy-engine/src/polisyos/ir/analytics/strategic.py` defines `FiniteStrategicPayoffTable` as a dense normal-form table. In `policy-engine/src/polisyos/foundry/methods/catalog/causal/strategic.py`, `_action_spaces` requires shared domains across player payoff tables, `_enumerate_profiles` enumerates their product, and `solve_strategic_response` computes best responses or Stackelberg outcomes from supplied tables and separately solves supplied macro tables.

The finite verifier `verify_finite_state_exact_abstraction` in `policy-engine/src/polisyos/ir/analytics/abstraction.py` checks a one-to-one variable map, parent structure, and lumpability of conditional distributions. It does not inspect player-action maps, legal deviations, payoff correspondence, or output maps. `_try_macro_abstracted` sets `abstraction_transfer_status = "not_established"`. The test `test_macro_equilibrium_is_diagnostic_even_with_exact_causal_certificate` in `policy-engine/tests/unit/foundry/methods/catalog/causal/test_strategic.py` checks that the summary blocks the selected macro equilibrium and keeps it diagnostic. The missing game-transfer capability is `verification_missing`. The earlier omitted-action check is one witness. A quotient must cover every member of every proposed fiber.

## Allowance auction case

A concrete design choice is whether an evaluator can merge nearby bid prices when comparing California allowance-auction rules. CARB’s Detailed Auction Requirements and Auction Examples both carry an issue date of December 18, 2026. They describe one sealed round, 1,000-allowance lots, multiple bids, post-window evaluation of guarantees and limits, and settlement by ranking qualified bids until supply is exhausted. CARB’s 2027 annual reserve notice, issued December 1, 2026, sets the California reserve at $30.38. [Detailed Auction Requirements, Dec. 18, 2026](https://ww2.arb.ca.gov/sites/default/files/cap-and-trade/auction/auction_requirements.pdf) · [Auction Examples, Dec. 18, 2026](https://ww2.arb.ca.gov/sites/default/files/cap-and-trade/auction/auction_examples.pdf) · [2027 Annual Auction Reserve Price Notice, Dec. 1, 2026](https://ww2.arb.ca.gov/sites/default/files/2026-12/nc-2027_annual_reserve_price_notice_joint_auction.pdf). These sources cover a specific linked cap-and-trade auction and dated inputs.

In a one-lot calculation, assume limits are nonbinding. A values an allowance at $36 and may submit $31 or $32 for 1,000 units. B submits $31.50 for 1,000. All prices exceed the $30.38 reserve. At A=$31, B wins at $31.50 and A gets zero. At A=$32, A exhausts supply, pays $32,000, and earns $4,000 surplus. One “high” fiber for A’s two prices changes allocation, settlement price, and payoff. A $31 lift hides the $4,000 within-fiber gain. A $32 lift cannot represent the $31 member. Values and supply here are illustrative, not a replay of an auction.

The control sets A’s guarantee at $31,000 while leaving its submitted $32,000 schedule in the action set. After close, CARB’s administrator rejects that 1,000-lot quantity. Accepted allocation and settlement should match the schedule without that lot. The audit output should still record the rejection. This separates a bidder’s submission strategy from the administrator’s qualification move. A marginal tie-break draw is an institutional or chance move with an output distribution, not a bidder deviation.

## Constructive criterion

Freeze state, rule version, participant set, available information, supply, reserve, eligibility, guarantees, and other limits. For each player i, define submitted legal actions `A_i`, quotient `q_i: A_i -> Abar_i`, fibers `F_i(Abar_i)`, and executable lift `L_i(Abar_i)`.

1. Cover every submitted legal action once. Keep qualification and settlement explicit so rejected lots remain represented submissions.
2. At each lifted profile, compare every legal unilateral deviation, including moves inside the current fiber, against every scoped micro-profile of opponents’ fibers. Let Delta_micro be the target game’s deviation gain and Delta_macro the gain for the corresponding class move. Exact in-scope transfer requires equal best-response ordering, no profitable within-fiber move, and matching tie or selection behavior.
3. Recompute `delta = max(0, Delta_micro - Delta_macro)` over every player, scoped profile, opponent micro-profile, and legal deviation. A within-fiber deviation has Delta_macro = 0 even when the macro table’s represented payoffs differ. Thus delta bounds any missed target-game deviation gain relative to its macro counterpart. An abstract epsilon-equilibrium then supports only an epsilon-plus-delta regret bound for this model and scope.
4. Define the output map over participant-level allocation, price, payment, rejected quantity, and unsold supply. Require the projected micro output to equal the abstract output for every scoped profile. Preserving totals alone cannot support participant-specific payment claims.

Waugh et al. separate information-set merging from action-set restriction and show that abstraction quality need not improve monotonically. Their poker results do not establish this auction criterion. [Abstraction Pathologies in Extensive Games, Definition 4 and §3](https://www.kevinwaugh.com/pdf/aamas09.pdf). OpenSpiel 1.6.10’s best_response computes unilateral responses in the supplied game. Its matching test checks known NashConv on Kuhn poker, including zero for an optimal policy. This supplies a deviation calculation after the game is specified, while abstraction validity remains outside that calculation. [OpenSpiel best_response](https://github.com/google-deepmind/open_spiel/blob/v1.6.10/open_spiel/python/algorithms/exploitability.py) · [OpenSpiel matching test](https://github.com/google-deepmind/open_spiel/blob/v1.6.10/open_spiel/python/algorithms/exploitability_test.py).

## Recommendation

Grouping bids by price distance and using representative macro tables is cheaper. Keeping the fine table as source and verifying fibers, lifts, deviations, and output projection is safer. Reuse the current abstraction producer for its causal claim. Keep MACRO_ABSTRACTED diagnostic while strategic transfer remains unverified.

The pattern pass is P05, P10, P17, P24, P37, and P38. A semantic probe should hold the causal certificate fixed and change only A’s $31/$32 fiber. The unsafe quotient should lose transfer status. Its control keeps the $32 submitted schedule and applies the $31,000 guarantee. Accepted market outcomes should match the case without that lot, while the audit output records its rejection. I did not run the probe or product tests. The recommendation is falsified if exhaustive comparison over all scoped opponent profiles finds identical within-fiber deviation gains and a commuting allocation, price, payment, and rejection output map.
