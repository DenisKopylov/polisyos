# Natural mediation can stay unidentified after perfect node interventions

## Decision

Should a numerical natural-mediation estimate receive point-identified status when mediator–outcome response coupling is unknown? Require an explicit evidence or assumption basis for that coupling, or emit bounds and a limitation.

## An exact observational and interventional tie

Let randomized `A` and independent fair bits `W,C` be binary. Two structural models differ only in the coupling of mediator response `M(0)` and outcome modifier `V`:

- High coupling: `M(0)=W`, `M(1)=C`, `V=W`.
- Low coupling: `M(0)=W`, `M(1)=C`, `V=1-W`.

In both, `M=M(A)` and `Y=A·M·V`. Under `A=0`, both yield `M=W, Y=0`. Under `A=1`, `M=C` is independent of fair `V`, so both have the same joint law: `P(M=0,Y=0)=1/2`, `P(M=1,Y=1)=1/4`, `P(M=1,Y=0)=1/4`. Every joint intervention `do(A=a,M=m)` also agrees because `Y=a·m·V` with fair `V`. Perfect observational data and all interventions on observed nodes `A,M,Y` cannot distinguish these models. Their total effect is `1/4` in both.

The standard natural indirect effect at treatment level 1 is `NIE₁=E[Y(1,M(1))-Y(1,M(0))]=1/4-E[M(0)V]`. It is `−1/4` in the high-coupling model and `+1/4` in the low-coupling model. The natural direct effect is `1/2` and `0`; both decompositions still sum to the same total effect. Robins and Greenland show that randomizing exposure alone does not generally separate direct and indirect effects ([1992](https://pubmed.ncbi.nlm.nih.gov/1576220/)). Here the marginals `M(0)` and `Y(1,1)=V` are both one-half, but their joint probability `q=E[M(0)V]` is not observed.

The tie breaks if `q` is measured. `V` is pre-treatment here. Independently measuring `V` with natural `M` in the randomized `A=0` arm directly reveals `q=P(M=1,V=1 | A=0)`: `1/2` versus `0`, while both worlds retain fair `V` and total effect `1/4`. A stale or unvalidated proxy for `V` supplies no joint evidence. Alternatively, `M(0) ⟂ V` forces `q=1/4` and `NIE₁=0`, but that is an assumption. With both marginals one-half, Fréchet bounds give `q∈[0,1/2]`, hence the sharp `NIE₁∈[−1/4,1/4]`. A measured pre-treatment covariate supports conditional mediation only if it blocks the common cause and exchangeability, consistency, and positivity are justified. Imai, Keele, and Yamamoto state sequential ignorability and recommend sensitivity analysis because it is not directly testable even in randomized treatment trials ([2010, Assumption 1 and Theorem 1](https://imai.sites.fas.harvard.edu/research/files/mediation.pdf#page=1)).

## Keep the estimands distinct

The controlled direct effect at `M=1`, `E[Y(1,1)-Y(0,1)]=1/2`, is identified by the node-intervention laws in both models. Changing the `A→M` channel while holding `A→Y` at baseline gives `E[Y(0,M(1))-Y(0,M(0))]=0` in both, because the response has an `A×M` interaction. Neither is the standard `NIE₁`. Pearl defines edge-restricted path effects by assigning treatment values to selected causal channels ([2001](https://ftp.cs.ucla.edu/pub/stat_ser/R273-U.pdf#page=1)); that query differs from substituting one unit’s natural mediator under another treatment. A recanting district is the relevant obstruction when hidden mediator–outcome causes are allowed: two models can share observed and interventional distributions yet disagree on a path-specific counterfactual ([Shpitser, 2013](https://doi.org/10.1111/COGS.12058)). In a Markovian DAG, splitting treatment edges at the root does not itself create a recanting witness ([Avin, Shpitser, and Pearl, 2005, Definition 10 and Theorem 5](https://ijcai.org/proceedings/2005/100)).

## PolicyOS path and proposed closure

`MediationDecomposition.nie` in `policy-engine/src/polisyos/ir/analytics/mediation_effects.py` is exactly `E[Y(1,M(1))-Y(1,M(0))]`. The numerical `PathSpecificEffectEstimator.pure_step` in `policy-engine/src/polisyos/foundry/methods/catalog/causal/path_specific.py` calls `_identify_path_specific` with `adjacency=None`; that helper treats missing graph structure as no witness and proceeds to the cross-fitted EIF. `causal_engine/sensitivity.py` dispatches its `semiparametric` mediation method to this estimator.

`causal_engine/identification.py::_identify_path_intervention_backend` calls `path_specific_identify.py::identify_path_specific` and returns status, witness, and symbolic AST metadata. Its scope is DAG/ADMG, pre-treatment conditioning, base-effect identification, and a width budget. The canonical tests inspected cover a simple chain and a two-mediator recanting district, but no root-split control. The adjacent estimator helper test `test_recanting_witness_detects_bypass_path` expects the ordinary `A→M→Y` plus `A→Y` root split to be a witness; the canonical engine’s similar bypass branch appears to repeat this false positive although Avin’s criterion excludes splitting at root `A`. The estimator helper also misses the shared-prefix kite `A→R→M→Y, R→Y` when only `M` is named as mediator. These are source-derived review concerns; no tests were run.

The inspected path construction uses `PathSpecificNode`’s default `reference_treatment=0` (the type allows other values), while `MediationDecomposition.nie` holds the outcome-side treatment at 1. Under interaction these are different estimands.

Edge lowering is symbolic: `ast_lowerer.py::lower_edge_intervention_node` emits `causal.compiler.edge_intervention@1.0.0`; `nuisance_resolver.py::EdgeInterventionPassthrough.pure_step` preserves an operand (or returns `[1.0]`) without applying assignments numerically. Its matching test checks method FQN only. Thus `bridge_missing` remains between path proof and numerical mediation. Pattern pass: P01/P02, P04/P05, P10.

Keep EIF point estimates under explicit sequential ignorability and sensitivity, or require graph/path proof and an assumption profile before point estimation, returning bounds or a typed limitation when unresolved. Reuse the second path. Bind graph/path version, variables, data/intervention refs, assumptions, and verifier. A stale graph or unknown `M↔Y` must not default to independent errors. Reviewer output should show target paths, measured coupling evidence, assumption status, and the reason for any bound. Results remain candidate evidence; policy claims need their own custody checks.

Use the pair above as the numerical discriminator. A root-split DAG with independent errors should remain the positive control; the same query with a recanting district should become bounded or blocked. The two SCMs must preserve all observed and node-intervention laws while producing different `NIE₁`. Falsification would be a consumer trace showing the estimator already refuses the second world unless a resolved cross-world assumption is present, while the root-split control remains identified. No tests or product experiments were run.

Scope boundary: `modelcode-03.md` varies a total effect under equal laws; `structure-*` varies graph structure. `resolution-02.md` and `interactions/charts-06.md` concern individual gain/loss coupling. This note isolates mean natural mediation.
