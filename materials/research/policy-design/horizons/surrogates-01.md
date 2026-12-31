# Overlapping treatment variables must not be summed away

**Candidate research.**

## Decision

Should a Z-intervention input contain a variable in the queried treatment set? Keep that case available only through an overlap-aware identification route. Reserve `make_z_transport_estimand` and its direct shortcut for disjoint summation covariates. The current status `IDENTIFIED` can accompany an AST whose sum binds the treatment itself.

## Confirmed path

`policy-engine/src/polisyos/ir/analytics/estimand.py::make_z_transport_estimand` builds `Σ_Z P_exp(Y | do(X), X, Z) P*_target(Z)`. It does not check `X ∩ Z`. `id_engine/core.py::_z_transport_direct_pass` runs before the later ID fallback in `id_engine/transport.py::z_id_algorithm`. On a graph `X → Y` with `treatment={X}` and `z_interventions={X}`, the shortcut's non-descendant set is empty, so it returns `IDENTIFIED`. The symbolic gold case in `tests/unit/foundry/methods/catalog/causal/test_symbolic_gold_suite.py::Z_ID_CASES` expects `Σ_X P(Y | do(X), X, X) P*(X)` for this input.

The repeated conditioning name is redundant in the AST resolver. `EstimandAST.normalize()` sorts and deduplicates each `DistributionRef.conditioning`, and `schema_resolver.py::_variables_in_ref` collects names into a set. Both retain the surrounding `SumNode(summation_vars=(X,))`. That binder removes the treatment from the returned factor and adds a target `P*(X)` data requirement. The expression therefore requests the target's natural treatment prevalence while its `query_str` still claims `P*(Y | do(X))`.

Partial overlap also reaches the shortcut. With `treatment={X1,X2}`, `z_interventions={X1,M}` and a graph where its separation check passes, `_z_transport_direct_pass` converts the whole treatment set to the single string `"['X1', 'X2']"` before calling the constructor. The AST then names that string as one intervention and conditioning variable, while summing `X1,M`. This is a source-derived predicted AST, not a run.

## Causal reference and observable consumer

Bareinboim and Pearl's original z-identifiability definition has disjoint treatment, outcome and surrogate sets. Lee and Honavar's generalized result explicitly permits overlap. It reduces identification of `P_x(y)` to identification of `P_{x\z}(y)` in `G_{z∩x}` and delays use of experiments on `X∩Z` in its algorithm. That supports a separate overlap-aware derivation, not the current direct sum formula. Their result assumes the stated causal graph and available intervention distributions. Transport to another population additionally needs a selection-diagram account of what differs between source and target, as Bareinboim and Pearl's transportability algorithm specifies. ([Bareinboim and Pearl, z-identifiability](https://proceedings.mlr.press/r10/bareinboim12a.html), [Lee and Honavar, generalized z-identifiability, pp. 4–5](https://faculty.ist.psu.edu/vhonavar/Papers/lee-uai2013.pdf#page=5), [Bareinboim and Pearl, transportability](https://doi.org/10.1515/jci-2012-0004))

For an exact reference, let source and target share the binary structural equation `Y := X`, and let the source experiment randomize `X`. The correct response law is `P*(Y=1 | do(X=x)) = x`. If target `P*(X=1)=0.25`, the gold AST's sum yields 0.25, a natural mean that has no free intervention value. Changing target prevalence to 0.75 changes that scalar to 0.75 while the correct response law stays `0` at `x=0` and `1` at `x=1`.

`fuse_experimental_observational()` renders the AST into `FusionResult.fusion_formula_latex` and returns a formula projection. It does not execute that AST. If a caller sends the AST to the generic compiler, `classify_estimand()` labels EXPERIMENTAL plus TARGET as transport reweighting. `lower_sum_node()` passes the treatment summation name, while `Marginalizer.pure_step()` sums the whole operand and ignores `summation_vars`. No variable-specific numerical execution is established by these paths. The overlap branch is `semantic_test_missing`. The graph-relative status does not establish that source data exist, are current, or can be transported as claimed.

## Recommendation and discriminator

Two routes compete. Rejecting every overlap is simple and fails closed but discards valid experiments on the treatment itself. Keeping the current constructor and merely deduplicating names preserves API convenience while retaining variable capture. Use the published generalized algorithm for overlap, return `ORACLE_NEEDED` when its proof and AST are unavailable, and keep the existing constructor's summation set disjoint from treatment. Return a typed AST with treatment values free, source experiment refs, target covariate refs and proof steps. The institution remains responsible for authenticating the experiment and target data. PolicyOS can establish graph-relative identifiability under explicit assumptions.

Discriminating replay: feed the binary case above, then vary only target `P*(X)` from 0.25 to 0.75. Acceptance requires the identified response at each fixed `x` to stay unchanged and the selected references to omit `P*(X)`. A scoped disjoint control should preserve its standardized result when `M` is pre-treatment, source data actually include `do(X)` over shared support, and the declared selection assumptions warrant that transport. It makes no claim about the shortcut in other disjoint graphs. A partial-overlap control with `treatment={X1,X2}` must preserve two separate intervention variables. Falsify this recommendation if a source-resolved consumer already returns the free treatment-indexed law without the target-treatment factor, or a generalized independent derivation shows the current scalar is the requested effect. These replays were not run.

## Scope and pattern pass

[worldjoint-00.md](worldjoint-00.md) examines mZ-ID source ordering and tied domain laws. This case leaves that tie resolver untouched. `followup.md` discusses avoiding duplicate counted impacts in a time window. `interactions/refute-03.md` traces target applicability and the transport projection, while `interactions/meaning-04.md` covers local HTE reuse. None tests whether a treatment variable is captured by the Z summation.

Relevant patterns are P04, P05, P10, P32 and P38. The gold formula is a string witness, so it cannot establish semantic adequacy. The difference between a redundant condition and a bound treatment variable is the deciding property. Tikka, Hyttinen and Karvanen's do-search paper describes a sound search over do-calculus for varied observational and experimental inputs. Its `dosearch()` entry point parses data, query and graph before requesting a derivation. It is a candidate for an independent symbolic check, not a completed replay here. ([do-search paper](https://doi.org/10.18637/jss.v099.i05), [dosearch source](https://github.com/santikka/dosearch/blob/master/R/dosearch.R#L3256-L3328), [CRAN package record](https://cran.r-project.org/web/packages/dosearch/index.html))
