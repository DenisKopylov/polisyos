# Economic policy, linked models, and distribution

**Candidate synthesis of the [five case studies](economy-01.md).** The cases span subsidy additionality, benefit receipt, road pricing, supply chains and carbon borders. The common architecture question is how to join evidence about the same policy without changing what each datum means.

## Evidence from five settings

An announced subsidy, legal clearance, contract, payment, milestone, operating facility and induced investment are distinct events. Germany’s Intel case records an offered subsidy and a later canceled project. Cancellation shows that the offer did not deliver capacity. It does not reveal what the company would have done without the offer. “Additionality” must specify whether it means domestic location, global capacity, timing, scale or technology. [Industrial subsidy study](economy-01.md)

The UK Department for Work and Pensions reported receipt among families estimated eligible and the share of estimated entitlement claimed. Administrative receipts supply part of the numerator. A survey and policy simulation estimate the eligible population. The agency cautions that the residual can include processing delay and is not necessarily families who never applied. Receipt, entitlement and intentional non-claim are different claims. [Take-up study](economy-02.md)

A reduction in priced-zone entries omits route, departure-time, mode, destination and trip decisions. London and Stockholm report diversion alongside reductions inside priced areas. New York’s 2026 parking study reports generally small observed changes that are not clearly attributable to tolling. The evidence supports tracing spillovers, while keeping a local movement separate from its cause. [Congestion pricing study](economy-03.md)

Input-output accounting estimates production requirements under a specified shock. Regional multipliers are useful for defined demand scenarios. They cannot by themselves show how a supplier shortage propagates through real buyer relationships when substitution, inventory or capacity binds. National accounts and firm-level network evidence answer different questions and have different time coverage. [Supply chain study](economy-04.md)

For the EU Carbon Border Adjustment Mechanism, legal coverage and the party responsible for reporting or paying do not establish who ultimately bears the cost or whether global emissions fall. Sector projections can screen exposure. A global leakage claim needs production-linked emissions and shipments across destinations, including possible rerouting of dirtier output. [CBAM study](economy-05.md)

## What this changes in PolicyOS

One shared calculation would erase distinctions. The common layer should describe the causal question. Record the intervention, affected units, geographic reach, effective time, baseline, counterfactual, outcome and recipient groups. Carry units and classifications, source and coverage, data vintage, rule version, assumptions, uncertainty, allowed use and verification status. Keep observed administrative events, simulated values and proposed events typed separately. A model output can serve as conditional evidence while remaining separate from the institution that sets eligibility, awards aid, collects tolls or determines customs liability.

Economic calculation already exists. `foundry/methods/catalog/microsim/static.py:79` exposes a one-period household estimator over market income and survey weights. `ir/observation/contract_compilers.py:2012` compiles regional-sector flows into a typed Leontief bundle. `scientist/nodes/builtins/simulate/welfare_ge.py:695–710` reads such a bundle as a model input. These are counterexamples to a claim that tax and input-output calculations are absent. They do not establish a validated joint path for take-up, behavioral responses, prices, supplier substitution and cross-border emissions. `foundry/agent_sim/world/models.py:279–314` defines a rich synthetic world but no observed transaction-edge input. Synthetic links test logic; they cannot attest a real supply chain.

Prefer existing producers and consumers, then extend an explicit bridge. A local rule engine such as [OpenFisca](https://openfisca.org/doc/key-concepts/reforms.html) may supply jurisdiction-specific tax calculations when its law and package fit. Its documentation says default calculations omit behavioral feedback. Use [OECD inter-country input-output tables](https://www.oecd.org/en/data/datasets/inter-country-input-output-tables.html) as dated sector accounts with defined geographic coverage. Neither is an all-purpose policy simulator. A new runtime or universal country taxonomy is unjustified until a connected real case fails the available route.

Coupling should be conditional and inspectable. Calculate a mechanical household or sector effect first. Add a behavioral response only where identified or calibrated evidence supports it. Feed changed quantities, wages, prices, demand or emissions through a declared sequence with stopping rules and uncertainty. Reconcile balances and inspect group and geographic outcomes at each bridge. If classifications, units, periods or population definitions do not match, preserve separate results and the unresolved join. Linked sources and transformed datasets share lineage and do not automatically provide independent confirmation.

## Minimum discriminating tests

- Hold subsidy terms fixed and change only an authenticated no-aid financing decision. Additionality changes only for the specified outcome.
- Hold eligibility fixed and change claimant friction. Predicted receipt and later observed receipt are distinct. Without matched receipt, take-up remains unverified.
- Change a cordon toll while observing alternative routes, periods and modes. A reduction inside alone cannot establish network relief or who bore delay.
- Hold regional totals fixed and rewire supplier links. If real edges do not improve held-out shock predictions, do not claim network-mediated propagation.
- Compare CBAM importers around a legal threshold under matched products, origins and emissions classes, then read prices and shipments in every destination. Legal liability alone does not decide incidence or leakage.

Start integrated evaluation with a small known-answer balance check. Perturb one binding resource, behavioral assumption, geography crosswalk and effective date separately. Verify only dependent claims re-compute and the consumer can recover sources and uncertainty. Scale by verified consequences, with counts for generated cases, executions and completed obligations kept separate.

## Pattern pass

The main risks are **P17** if partial results are composed before interaction is supported, **P24** if historical behavior is carried into a changed incentive regime, **P10** if an aggregate passes while subgroup claims fail, **P14** if dependent inputs are counted as corroboration, and **P07/P08** if legal and measurement time are blurred. **P29/P32** keep shape or presence of evidence from becoming proof. Acceptance needs edge removal or rewiring, a changed effective date and an observational counterpart. The gap between a multiplier and a supplier network, or eligibility and receipt, is the semantic test.

**Decision:** build an evidence and composition bridge around current microsimulation, observation compiler, Foundry and welfare-GE owners. Keep external model engines optional and evidence-bound. Require one ordinary case to move from a legal rule and data through a reproducible consequence calculation to a consumer-facing uncertainty-aware recommendation before claiming cross-economy autonomy.
