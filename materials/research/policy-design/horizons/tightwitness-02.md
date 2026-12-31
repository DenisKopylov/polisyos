# Exact witnesses for allocation-only cyclic monotonicity

**Decision.** Keep negative-cycle existence exact and decide whether a persisted witness should be ranked by a declared cycle metric. The current consumer reacts to the verdict, so a severity ranking has no established action to change.

## Confirmed PolicyOS path

`policy-engine/src/polisyos/scientist/validation/verification/ic/service.py::_normalize_cyclic_monotonicity_grid` converts declared type coordinates and full allocation vectors to `Fraction`. If every payment is omitted, `evaluate_incentive_compatibility` calls `_find_negative_cycle_for_cyclic_monotonicity`; its dense Bellman–Ford loop uses every original type label and weight `-c(i,j)`, where the implemented edge is `c(i,j)=(θⱼ−θᵢ)·xᵢ`. For the direct cyclic-monotonicity convention `d(i,j)=θᵢ·(xⱼ−xᵢ)`, sums of `c` around a closed type cycle equal sums of `d` around the reversed cycle. A found predecessor cycle is persisted as an `ICNegativeCertificate` with original labels, coordinates, and exact code-edge sum. Without a negative cycle, this branch normalizes the distance potential, synthesizes payments, and records `n(n−1)` comparisons; it does not run the pairwise deviation scan. Partially supplied payment rows raise during normalization and the service returns `semantic_validation_failure`.

`IncentiveCompatibilityPass.validate` stores the report and turns a negative verdict into a strict-profile blocker or a non-strict warning. It indexes the certificate ref. No inspected consumer ranks cycle severity. The matching `test_verify_incentive_compatibility_returns_cycmon_cycle_witness` checks the verdict, backend, and witness kind. Its three allocation vectors are distinct, so it cannot test fiber collapse or label lifting.

## The quotient and its boundary

Rochet’s characterization makes cyclic monotonicity the finite-cycle condition for quasi-linear implementability; the source also states why multidimensional monotonicity alone is insufficient ([Rochet, 1987](https://www.sciencedirect.com/science/article/pii/0304406887900073)). Heydenreich, Müller, Uetz, and Vohra define an allocation graph whose edge is the tight infimum over the type fiber and show that payment existence is equivalent to a node potential, itself equivalent to the cycle condition ([*Characterization of Revenue Equivalence*, §§3 and 4](https://ris.utwente.nl/ws/portalfiles/portal/6524526/ecta7168-3.pdf#page=5)). Thus quotienting equal outcomes is established theory. In the direct `d` convention, the equivalent class edge from allocation class A to B is the maximum original `d(i,B)` over source labels with `xᵢ=A`. Retain an attaining source label for every ordered class pair. Reversing this class cycle gives the current code’s orientation; its edge sums agree by telescoping the type-specific `θ·x` terms. The recovered original labels let a certificate replay the code’s exact edges.

The weak-monotonicity shortcut has a domain condition. Saks and Yu prove pairwise weak monotonicity sufficient on convex domains with finite range, then give a non-convex three-outcome counterexample ([2005, Theorem 1 and §7](https://www.cs.cmu.edu/~sandholm/cs15-892F15/p286-saks.pdf#page=1)). This input is a finite type grid, so that convex-domain result does not remove the cycle check.

## Rational discriminator

Let allocations be A=(0,0), B=(1,0), C=(0,1).

| Label | Type θ | Allocation |
| --- | --- | --- |
| a | (0,0) | A |
| a′ | (10,0) | A |
| b | (11,10) | B |
| c | (0,1) | C |

Every two-type cycle has sum `d(i,j)+d(j,i)≤0`; the six sums are 0, −11, −1, −1, −1, and −2. The representative-only cycle a→b→c→a sums to −2. The original cycle a′→b→c→a′ sums to `10 + (−1) + (−1)=8`, an impossibility. The current code emits its reverse, a′→c→b→a′, with edge sums 0, 9, and −1, totaling 8; Bellman–Ford therefore sees −8. The tight collapsed edge A→B is 10, attained by a′; retaining a as the sole representative loses the decisive cycle.

## Choice, experiment, and limits

Bellman–Ford remains a valid exact existence detector and may return an arbitrary violating cycle. Karp’s minimum-cycle-mean value gives a reproducible “most negative average edge slack” rank ([Karp, 1978](https://www.sciencedirect.com/science/article/pii/0012365X78900110)). A fixed cycle shortlist has no completeness guarantee. Karp’s proposed cycle reconstruction was later shown incorrect; Chaturvedi and McConnell give a corrected construction ([2017 note, §§1–2](https://www.cs.colostate.edu/~rmm/minCycleMean.pdf)). For a ranked certificate, pair a feasible potential on edges shifted by the exact minimum mean with a tight cycle whose shifted sum is zero, and retain each tight edge’s original maximizing label. This proves the optimum and lifts the witness. NetworkX 3.4.2’s `find_negative_cycle` recovers one cycle through Bellman–Ford predecessor state. Its matching tests cover a longer cycle from two start nodes, no cycle, and a single-edge cycle; they validate witness return and absence behavior, not strongest-cycle selection ([implementation, lines 2027–2092](https://github.com/networkx/networkx/blob/networkx-3.4.2/networkx/algorithms/shortest_paths/weighted.py#L2027-L2092); [tests, lines 575–588](https://github.com/networkx/networkx/blob/networkx-3.4.2/networkx/algorithms/shortest_paths/tests/test_weighted.py#L575-L588)).

Recommendation: keep the current exact negative verdict with a tight-edge quotient and liftable labels if the next consumer only needs impossibility. Add exact minimum-mean ranking only after a consumer names an action that changes with that rank. Minimum mean ranks average violation; mechanism theory does not make it a policy-impact score.

A distinguishing semantic test should compare the four labels above with exhaustive original-label cycles. Replacing a′’s first coordinate 10 by 1 changes the A→B tight edge to 1, making the displayed three-cycle sum −1 and removing this violation. Permuting labels while preserving values and allocations must preserve verdict and cycle mean. Falsify the quotient proposal if any generated finite case disagrees with original-label cycle existence or if a lifted edge does not reproduce its exact weight. These probes were not run.

**Pattern pass.** P10 calls for a semantic discriminator beyond the current marker assertion. P03 applies if the persisted witness is hidden from an eventual reviewer surface. P01/P02 become relevant only if ranked severity is wired to a real consumer. The mechanism verdict remains a proof about the supplied typed semantics; it does not establish a payment or action outside that declared fragment.
