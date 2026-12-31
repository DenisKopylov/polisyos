# Same-population surrogate trials need a real IDz bridge

Candidate research from source inspection and theorem review. The proposed fixtures were not run.

## Decision

Decide whether `z_id_algorithm` claims same-population z-identifiability or only the transport formula its name and consumers expose. Keep same-population identification distinct from cross-population transport. Extend the canonical ID engine only with a theorem-backed route that carries the actual `do(Z)` law through graph surgery into formula leaves. An `EXPERIMENTAL` domain tag alone does not bind an experiment on Z.

Prior `worldjoint-00.md`, `followup.md`, and `interactions/refute-00.md` cover MZ source selection, changing evidence, and rollout evidence. None traces same-population surrogate trials through this fallback.

## The theorem and a distinguishing case

Bareinboim and Pearl define z-identifiability from observational `P(V)` and experiments on disjoint Z in the same population. Their complete criterion permits `P(Y|do(X))` when ordinary ID succeeds, or when X intercepts every directed path from an experimental subset `Z0` to Y and the query is identifiable in surgically modified `G_Z0`. [The UAI paper](https://proceedings.mlr.press/r10/bareinboim12a.html) and [Bareinboim's dissertation, Chapter 6, Theorem 31](https://causalai.net/thesis-bareinboim.pdf#page=113) state the criterion. A [2013 transportability paper, §6](https://www.degruyterbrill.com/document/doi/10.1515/jci-2012-0004/html) distinguishes same-population surrogate experiments from transport across populations.

Use the published graph `W -> Z; Z -> X; X -> Y; W -> Y; W <-> Y; Z <-> Y; Z <-> X`. X and Z are disjoint, and the only directed Z-to-Y path runs through X. Surgery on Z removes incoming arrows and latent-parent links. In `G_Z`, the treatment effect is identified from the Z-trial conditional law, then averaged over observational `P(W)`. The independent `causaleffect` project documents `aux_effect` returning `Σ_W P_Z(Y|W,X)P(W)` where ordinary ID returns no formula. Its [CRAN 1.4.1 manual](https://cran.r-project.org/web/packages/causaleffect/causaleffect.pdf#page=6) defines the API, and its [upstream example](https://github.com/santikka/causaleffect/blob/master/README.md#surrogate-experiments-and-surrogate-outcomes) gives the graph and result.

A compact synthetic law has `P(W=0)=P(W=1)=0.5`. Under randomized `do(Z)`, let `P(Y=1|X=1,W=0)=0.2`, `P(Y=1|X=1,W=1)=0.6`, `P(Y=1|X=0,W=0)=0.1`, and `P(Y=1|X=0,W=1)=0.3`, with both X values supported in each W stratum. The formula gives risks 0.4 and 0.2 under `do(X=1)` and `do(X=0)`, so the risk difference is 0.2. These numbers are an expected fixture, not empirical data. A missing W=1 stratum or a stale Z-trial ref leaves the full-population effect unresolved.

## What the local fallback does

In `policy-engine/src/polisyos/foundry/methods/catalog/causal/id_engine/transport.py::z_id_algorithm`, the direct branch implements `Σ_Z P_z(Y|X,Z)P*(Z)`. `_z_transport_direct_pass` rejects bidirected edges touching X or Y unless both endpoints are in Z. The published graph has `Z↔X`, `Z↔Y`, and `W↔Y`, so the branch does not cover it. This target-population transport formula differs from the same-population theorem above.

The fallback next runs ordinary `id_algorithm` on the unmodified graph with `domain=EXPERIMENTAL`. It calculates `available_vars = nodes - Z` but passes all graph nodes to ID, without `G_Z` surgery or an active intervention set. `DistributionRef` in `policy-engine/src/polisyos/ir/analytics/estimand.py` distinguishes `domain`, `intervention_set`, and `dataset_ref`; the experimental label does not bind a factor to `do(Z)`.

The fallback then calls `idc_algorithm` once per Z variable as a conditional query. Shpitser and Pearl's complete IDC first applies Rule 2 action/observation exchange to eligible conditioned variables, then falls back to a ratio of two ID calls. [Figure 7 and Theorem 22](https://www.jmlr.org/papers/volume9/shpitser08a/shpitser08a.pdf#page=14) establish that conditional-query algorithm, not IDz. Local `idc_algorithm` has no Rule-2 exchange. It checks for a marginal hedge when conditions are non-descendants of X, then tries only the ID ratio. Here it returns the hedge. That ordinary-ID witness does not refuse z-identification using the same-population `do(Z)` law. Since the fallback never binds that law, this is an implementation false negative. Until a real IDz path exists, the bounded output should be `ORACLE_NEEDED` or unsupported, rather than a claim of theorem-level non-identification. No local replay was run.

## Rival and consumer boundary

A rival graph with `U -> X`, `U -> Y`, `X -> Y`, and an isolated Z is not z-identifiable. Two binary SCMs share `U~Bernoulli(0.5)`, `X=U`, and independent fair Z. In model A set `Y=X XOR U`; in model B set `Y=X(1-U)`. Both produce the same observed law, `X=U` and `Y=0`, and the same `P(X,Y|do(Z=z))` for either z. Yet model A gives risks 0.5 under both X interventions, while model B gives risks 0 and 0.5. The bow hedge between X and Y survives `do(Z)`. This matched-law rival prevents any rule that treats the presence of a Z experiment as sufficient.

The nearest consumer, `data_fusion.py::fuse_experimental_observational`, passes `obs_data_ref` as `dataset_ref` to `z_id_algorithm`; `exp_data_ref` appears in `FusionResult.required_datasets`, not AST leaves. `DataFusionEngine.pure_step` serializes the result. Its only direct source caller, `causal_engine/sensitivity.py::CausalEngineSensitivityMixin.data_fusion`, passes neither ref nor `exp_interventions` into `pure_step`; its query label is `P*`. No same-population experiment-to-formula bridge is shown.

## Recommendation and acceptance signal

A conservative option keeps the direct transport route and returns `ORACLE_NEEDED` or unsupported for cases it cannot classify. The recommended option extends the existing ID owner with complete IDz recursion, preserving intervention sets and data refs across surgery. Emit an AST with an experimental `do(Z)` leaf for `P_Z(Y|W,X)` and an observational leaf for `P(W)`. Candidate identification stays separate from admissibility or publication decisions.

Pattern pass: `P02` covers the missing bridge, `P04` status composition, `P10` semantic adequacy, `P32` experiment-ref binding, and `P37/P38` trial-law verification and graph/property divergence. Missing capability labels are `bridge_missing` and `semantic_test_missing`.

The replay should produce `aux_effect` and the 0.2 synthetic risk difference, or return `ORACLE_NEEDED`/unsupported without claiming theorem-level non-identification. The matched-law bow rival stays hedged. Removing `do(Z)` from the ref withholds identification; harmless renaming and input-order changes preserve the formula. The recommendation is falsified if the existing path already emits this two-law AST and refuses the rival. Require a bound `do(Z)` law before counting surrogate experiments as identifying evidence.
