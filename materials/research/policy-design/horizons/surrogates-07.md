# Experimental roles across dosearch and Ananke AID

Candidate research. Decision: keep distribution-role semantics in the existing `DistributionRef` path and use a small offline differential replay to test them. A symbolic formula is a candidate result. It does not prove that a study actually randomized the named variable.

## What the two implementations accept

CRAN `dosearch` 1.0.12 takes a set of source terms, one query, and a semi-Markovian graph. Each source is expressible as `P(A|do(B),C)`. Its API also accepts explicit transportability, selection-bias, and missing-data nodes. `R/dosearch.R::dosearch` parses the terms, query, graph, and special-node arguments before dispatching to its DAG or LDAG derivation path. The official manual documents the data and graph grammar, while the package vignette shows role-coded inputs and how `do(...)` differs from conditioning. ([`dosearch` 1.0.12 manual](https://cran.r-project.org/web/packages/dosearch/refman/dosearch.html#dosearch), [`R/dosearch.R` parser and dispatch](https://github.com/cran/dosearch/blob/1.0.12/R/dosearch.R#L410-L444), [package vignette](https://cran.r-project.org/web/packages/dosearch/vignettes/dosearch.html))

Ananke 0.5.0's `OneLineAID` takes an ADMG, treatment and outcome sets, and experiment ADMGs with intervened vertices fixed. Source checks the ancestral-subgraph condition, compares allowed with required intrinsic sets, and returns a Boolean; `functional()` renders a factorization. This API takes no sample values, dataset IDs, selection nodes, or transport domains. The pinned 0.5.0 release metadata and official source docs identify the implementation, while the surrogate example shows its input and output. ([Ananke 0.5.0 release](https://pypi.org/project/ananke/0.5.0/), [`OneLineAID` source](https://ananke.readthedocs.io/en/latest/_modules/ananke/identification/one_line.html#OneLineAID), [surrogate-experiment example](https://ananke.readthedocs.io/en/latest/notebooks/identification_surrogates.html))

Lee and Shpitser prove aID sound and complete for ancestral marginal interventional inputs, the class used by Ananke's partial-experiment example. Tikka, Hyttinen, and Karvanen describe do-search as sound and complete for previously characterized do-calculus classes; their paper marks completeness for the fully general arbitrary-input problem as unknown. That means aID supplies the known-answer case below, while do-search supplies an independent parser and search implementation whose result is still an empirical differential. ([Lee and Shpitser, *Identification Methods With Arbitrary Interventional Distributions as Inputs*](https://arxiv.org/abs/2004.01157), [Tikka et al., *A General Search-Based Approach*](https://www.jstatsoft.org/article/view/v099i05))

## PolicyOS seam

`DistributionRef` records outcome variables, conditioning variables, `intervention_set`, `domain`, and `dataset_ref` in `policy-engine/src/polisyos/ir/analytics/estimand.py:157-183`. `DatasetEntry.available_interventions` and `DataKnowledgeBase.can_identify_distribution` represent intervention availability in `policy-engine/src/polisyos/ir/analytics/knowledge_base.py:50-127`. `ast_lowerer.lower_distribution_ref` consumes that availability and can emit `causal.data.distribution_read@1.0.0`; `estimand_compiler._apply_knowledge_base` uses the same registry to adjust estimator confidence and notes (`policy-engine/src/polisyos/foundry/methods/catalog/causal/ast_lowerer.py:225-269`, `estimand_compiler.py:1383-1435`). In these inspected modules, the role is an availability declaration. Verification that an external assignment record actually supports that role remains upstream. The code path does not call either external solver.

## Differential replay

Use the four-variable AID example from the Ananke notebook. Its graph has `X1 -> W -> Y`, `X2 -> Y`, and bidirected edges `X1 <-> X2`, `X1 <-> W`, and `X2 <-> Y`. The target is `P(Y|do(X1,X2))`. Two experiments provide `P(W|do(X1))` and `P(W,X1,Y|do(X2))`. Ananke's published example uses an ancestral subgraph for the first experiment and reports `True` with a formula that combines those two laws.

The same terms can be submitted to do-search without fitting either distribution:

```r
query <- "p(y|do(x1,x2))"
graph <- "x1 -> w\nw -> y\nx2 -> y\nx1 <-> x2\nx1 <-> w\nx2 <-> y"
data <- "p(w|do(x1))\np(w,x1,y|do(x2))"
fit <- dosearch::dosearch(data, query, graph)
list(dosearch::is_identifiable(fit), dosearch::get_formula(fit))
```

The positive input has exactly two source terms. The cited aID result identifies the target, so do-search should return an equivalent formula. For the role mutation, replace `p(w|do(x1))` with `p(w|x1)` and leave the second term unchanged. Do not append a third term, since that would retain the experiment. Run a separate removal case too. The old formula cannot be reused on either altered input. In Ananke, remove the first fixed experiment and run `OneLineAID.id` with the remaining one; its source rule requires the target's intrinsic sets to be covered, unless another input supplies them. The official notebook reports `False` for ordinary `OneLineID` on the same graph with observational data alone. Source-order permutation should preserve status and equivalent normalized formula.

For PolicyOS, bind the two positive terms to refs, then run the observational replacement separately. Hold graph, domain, outcome, time window, and artifacts fixed while changing only `intervention_set` and assignment evidence. Missing or stale evidence should limit the candidate and preserve the unresolved source. This replay was not installed or run.

## Recommendation and pattern pass

Use do-search and Ananke AID as offline comparators before considering an adapter. Reuse `DistributionRef`; accept a formula only after source role, provenance, population, and period resolve and check independently. Require the consumer disposition to change on role removal, with source-order status stable. The replay is falsified if the consumer already rejects factor removal or a verified alternate derivation preserves the target without it. This extends `worldjoint-00`'s brief do-search reference to experimental grammar and partial trial coverage, while `modelcode-03` already surveys Ananke at package level. No runtime bridge is claimed (`bridge_missing`).

Pattern pass: P04/P05 cover status and authority boundaries, P07/P08 cover rule and time replay, P10/P29/P38 require a semantic consumer check, and P32/P37 require resolving and verifying the intervention-role predicate before it can support a claim. P14 matters if the same study is supplied twice.

A missing or misclassified experiment should remove its factor and leave the affected claim limited until the role is re-established. No experiment or product test was run.
