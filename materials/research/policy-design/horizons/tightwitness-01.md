# Keep the Strongest Explicit-Payment DSIC Deviation

Candidate research for the finite explicit-payment `cycmon_grid` path.

## Decision and local path

Should this path retain the first profitable pair or the largest exact gain over its declared menu? One deviation establishes a negative certificate. The strongest witness can guide review and repair.

`_normalize_cyclic_monotonicity_grid` in `policy-engine/src/polisyos/scientist/validation/verification/ic/service.py:385-429` validates declared structure, converts rows to `Fraction`, and requires payment labels on all rows or none. `_cyclic_monotonicity_deviation_witness` at `service.py:1045-1085` scans true types and reports in row order, returning at the first strict positive gain. Its witness stores labels, utilities, and gain. `ICNegativeCertificate` carries the witness and input digest. `verify_incentive_compatibility` persists the report and certificate with request inputs at `service.py:2247-2271`. `IncentiveCompatibilityPass` indexes refs and turns a negative report into a strict-profile blocker or other-profile warning at `policy-engine/src/polisyos/scientist/governance/passes/incentive_compatibility_pass.py:152-171,254-298`.

The cycmon route tests at `policy-engine/tests/unit/scientist/governance/test_ic_verification.py:706-752` use payment-free fixtures. A different backend’s explicit-payment negative test is at lines 578-605. I found no test of explicit cycmon payments, duplicate allocations, or maximal witness selection. The proposed enhancement is `semantic_test_missing`, not a demonstrated verdict defect. `fractures-06.md` covers elicitation and finite direct IC. This note isolates cyclic-grid witness selection.

## Evidence and comparison

Read Rochet’s publisher abstract on quasi-linear rationalizability [Rochet 1987](https://www.sciencedirect.com/science/article/pii/0304406887900073), Rochet and Choné’s §2.3.2 and Lemma 1 on indirect utility and price schedules [1998](https://www.math.utoronto.ca/mccann/1855/papers/rochetchone98.pdf), Saks and Yu’s definition and finite-range, convex-domain theorem [2005, §§1–2](https://www-2.cs.cmu.edu/~sandholm/cs15-892F07/p286-saks.pdf), and Bikhchandani et al.’s Wiley abstract on multidimensional DSIC [2006](https://onlinelibrary.wiley.com/doi/10.1111/j.1468-0262.2006.00695.x). These sources constrain the utility model and domain. They do not prove an institution’s input menu complete.

The FCC’s Auction 1001 reverse auction is a real public mechanism. Rule ¶110 gives stations a lower price for a held relinquishment option and a choice to accept, switch to an available option, or exit. A switch can require a fallback. A winning bid binds the station to accept at least the offered payment. The FCC released non-winning bid records after a two-year confidentiality period [FCC 15-78, ¶¶110–112](https://docs.fcc.gov/public/attachments/FCC-15-78A1_Rcd.pdf#page=60), [FCC DA 19-307](https://docs.fcc.gov/public/attachments/DA-19-307A1_Rcd.pdf#page=1). This grounds real option and payment rows. Assignment feasibility and option hierarchy couple stations, so a one-agent grid cannot certify this auction. The FCC owns the rule.

OpenSpiel’s `BestResponsePolicy.best_response_action` takes the maximum counterfactual-reach-weighted action value over legal actions [function](https://github.com/google-deepmind/open_spiel/blob/master/open_spiel/python/algorithms/best_response.py#L1243-L1254). Its `test_best_response_is_a_policy` checks a Kuhn Poker action map and specifies that a tied action resolves to the lowest action id [matching test](https://github.com/google-deepmind/open_spiel/blob/master/open_spiel/python/algorithms/best_response_test.py#L594-L624). This is an argmax and tie-test reference. It computes a best response to a fixed game policy over information states, not DSIC for a priced direct mechanism.

## Proposal and experiment

A full scan retaining the global maximum is the simplest reference, O(n²d) for n rows and dimension d. Compression groups report offers by allocation and keeps p_min(x), the cheapest price for each x. For each true row i, compute phi(v_i) = max_x(v_i · x - p_min(x)) and subtract its original truthful utility v_i · x_i - p_i. Retain the largest positive gain over all true rows. Cost is O(nKd) for K distinct allocations. A higher-priced duplicate cannot improve any type’s utility. Keep every truthful row and its original price as baseline. Preserve the cheapest offer’s label and all tied maximizers. Prefer compression when K is materially smaller than n and compare with the full-scan maximum.

Proposed exact rows in this order:

| label | type v | allocation x | payment p |
| --- | --- | --- | ---: |
| `tH` | (2, 1) | (1, 0) | 3 |
| `tL` | (1, 0) | (1, 0) | 1 |
| `tB` | (0, 1) | (1, 1) | 0 |
| `t0` | (0, 0) | (0, 0) | 0 |

For `tH`, truthful utility is -1. `tL` yields 1 and gain 2. `tB` yields 3 and gain 4. The current loop returns `tL` after one comparison. The strongest witness is `tH` to `tB` at gain 4, preserving both rows’ labels, coordinates, allocations, prices, and utilities. Add `tB2` with the same allocation and price to test an exact tie. A same-allocation, same-price report must yield zero gain under weak IC.

For bounds, keep the `tH` baseline and price an alternative (1,1) allocation at 4. Its gain is v₂-1. Over closed v₂∈[0,1], the exact maximum is zero at the endpoint. Price 3999/1000 makes it 1/1000. This bounds one offer against one baseline. A continuous-domain DSIC claim needs the truthful allocation and payment rule across the type set.

For an omitted-row control, h has v=2, x=1, p=3 and the institution permits l with x=1, p=1. Removing l hides gain 2. A positive result then covers only supplied rows. Bind completeness to the authoritative offered menu or leave the wider claim unresolved. Compare compressed and exhaustive maxima, verdict, and tied labels. The experiment is proposed, not run.

## Boundary

P10 applies to witness adequacy. P37 applies to supplied-row completeness. Normalization checks completeness within the declared artifact. Completeness against actual offered reports is supplied or not established unless bound. P05 keeps this semantic certificate within its authority. PolicyOS can expose deviations over typed rows. It cannot set the institution’s menu or certify auction truthfulness from a partial table. A different maximum or lost tied label falsifies the recommendation.
