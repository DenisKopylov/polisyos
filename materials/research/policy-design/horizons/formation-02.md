# Shadow prices can rank scarce resources but cannot certify complementary policy bundles

## Decision

Should PolicyOS use distributed scarcity prices as the coordination rule across designs, or as a search signal feeding an exact joint consumer? Use prices to rank candidate subproblems and expose bottlenecks, then use an integer master to check bundles against shared capacity at the same evidence cutoff.

## Confirmed PolicyOS path

`ResourceLP` is continuous. Its SciPy branch calls `linprog`; its OR-Tools branch creates GLOP `NumVar`s. Metadata describes duals as shadow prices, but `OptimizationResult` has no dual field and neither backend returns dual values (`foundry/methods/catalog/optimization/lp.py:119–128,186–228,288–410`, `.../optimization/protocols.py:993–1045`). The pinned SciPy 1.15.3 HiGHS adapter maps marginal values into `ineqlin.marginals`; its test checks RHS sensitivity by finite differences. PolicyOS calls `linprog` but drops that field ([SciPy adapter](https://github.com/scipy/scipy/blob/v1.15.3/scipy/optimize/_linprog_highs.py#L358-L366), [`test_marginals`](https://github.com/scipy/scipy/blob/v1.15.3/scipy/optimize/tests/test_linprog.py#L1649-L1669)). `KnapsackEstimator` supports 0–1 choices with one capacity. `BudgetMILP` supports integer variables and linear constraints, and its unit test compares a small optimum with complete independent enumeration (`.../optimization/combinatorial.py:34–72`, `.../optimization/milp.py:155–233`, `tests/unit/foundry/methods/catalog/optimization/test_methods.py:18–96`).

The portfolio consumer recomputes fit from `PortfolioResourcePlan`, but `JointPortfolioComparison.resource_basis` remains `consumer_asserted`. `read_policy_package_with_portfolio` reopens it, preserves `blocked` or `contested`, and caps an otherwise admissible package at `limited` (`runtime/quality/design_search_portfolio.py:2059–2085,2155–2165`, `runtime/quality/policy_package.py:1433–1480`). The inspected reader does not call these optimizers. The price-input route is absent/unallocated: there is no producer emitting duals, persisted price artifact, bridge into the portfolio consumer, downstream admission, or semantic test. `StrategicResponsePass` gates required response evidence and warns on approximate or multiple equilibria; it has no price input (`scientist/governance/passes/strategic_response_pass.py:41–58,145–181`).

Prior work in `../coordination-00.md`, `../sequence.md`, `../interactions/clearing-00.md`, and [alternative-00](alternative-00.md) covers resources, cutoff, and complements. `../synthesis.md` and `../followup.md` set the policy boundary.

## Theory and operating evidence

I read Dantzig and Wolfe’s 1960 paper at pp. 101–107. Parts respond to coordinator prices while a central program retains earlier offers and chooses a feasible mix. The method is for a linear program over convex sets, not a guarantee for indivisible designs ([“Decomposition Principle for Linear Programs”](https://doi.org/10.1287/opre.8.1.101)). Fisher’s 1981 review, §§1–2, says dualizing integer side constraints gives a bound useful to branch and bound. A bound does not certify a feasible integer allocation ([“The Lagrangian Relaxation Method for Solving Integer Programming Problems”](https://doi.org/10.1287/mnsc.27.1.1)). I read only the publisher abstract of Bikhchandani and Ostroy because the full text is restricted. It notes that nonadditive package values can require nonlinear package prices ([“The Package Assignment Model”](https://doi.org/10.1006/jeth.2001.2957)).

The NEMO Committee’s 18 December 2025 EUPHEMIA description, §§7.4–7.5, uses an integer order-selection master followed by a price check. If compatible prices cannot be found, cuts can reject an in-the-money block order ([EUPHEMIA Public Description, p. 51](https://www.nemo-committee.eu/assets/files/euphemia-public-description.pdf#page=51)). FERC Order 844 ¶13 and the 2023 ISO-NE IMM primer §4.5 document uplift for offered-cost shortfalls, including fixed start/no-load costs and reliability actions. These US records show market residuals, not PolicyOS authority ([FERC Order 844](https://www.ferc.gov/sites/default/files/2020-06/RM17-2-000.pdf#page=13), [ISO-NE IMM primer, pp. 30–31](https://www.iso-ne.com/static-assets/documents/2023/06/imm-markets-primer.pdf#page=38)).

## Small exact counterexample

At cutoff T0, three candidate packages each have value 10 and require two indivisible resource units. Capacities are A=1, B=1, C=1.

| Package | A | B | C | Value |
| --- | ---: | ---: | ---: | ---: |
| AB | 1 | 1 | 0 | 10 |
| BC | 0 | 1 | 1 | 10 |
| AC | 1 | 0 | 1 | 10 |

Integer enumeration selects any one package, value 10, and leaves one resource unused; this assumes free disposal, with the unsold unit clearing at zero price. At prices (5,5,5), every package has zero net value. Independent designers can request all bundles and use each resource twice, or all reject under a strict-positive rule. A tie-break that selects one package is the discrete coordinator. No nonnegative prices support AB. Free disposal forces pC=0. Excluding BC and AC requires pA,pB≥10. Then AB costs at least 20, above value 10. Package-specific prices can encode more complements but require a combinatorial master.

Keep a decomposable control with these capacities and values but one unique resource per package. Prices and the integer solver both allocate all three, value 30. These are constructed known answers, not estimates of real policy outcomes.

## Proposal and falsifier

Inputs include candidate bundle, authorized objective values, resource vector, owner, unit, period, population, source reference, valid and knowledge times, and solver/rule version. A price loop can prioritize search and locate a bottleneck. The exact master should read the same frozen snapshot and return allocation, feasibility, incumbent and bound, integrality gap, and unresolved source or coverage status. Show price movement beside the bundle read back by the package consumer.

If last-month capacity says one accessible vehicle while the current owner record is absent, compute branches and keep status limited or not established. A price cannot decide which institution’s record controls. Reuse `BudgetMILP` for small discrete cases. Give prices no power over approval, publication, statutory authority, or objective choice. The deploying institution retains allocation and delivery authority.

A distinguishing semantic test would compare price proposals with exact enumeration at the same cutoff, preserve the decomposable control, and leave a stale-input case limited. I did not run it or any product check. If a versioned package-price mechanism reproduces exact feasible optima on hidden complementary cases without infeasible tie resolution, price-driven rejection, or unpriced authority premises, I would reconsider the search-only recommendation.

**Pattern pass.** P02/P25 cover orchestration and search replay. P04/P05 keep status and authority load-bearing. P10 requires a semantic counterexample. P20/P21 ground objectives and capacity. P24 covers strategic change. P13 bounds the addition. Integrated price coordination still needs a producer, persisted artifact, bridge, consumer, and semantic test.
