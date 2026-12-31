# Compatible marginals can still leave causal effects open

**Decision.** Should an `identified` result from multi-source transport establish that submitted panels describe one coherent causal world? Keep graph-level query identification, source-to-target assumptions, finite-panel compatibility, and physical resource feasibility as separate decisions. A graph formula may be valid under its declared design while empirical panels conflict. Compatible panels can also leave counterfactual effects nonunique.

## Confirmed local path

`policy-engine/src/polisyos/foundry/methods/catalog/causal/id_engine/transport.py::mz_id_algorithm` normalizes each source to a domain ID, S-node variables, available interventions, and optional dataset ref. It prunes by graph c-component coverage, calls Z-ID or transport identification, and returns a symbolic formula and proof steps. It never opens the referenced datasets or inspects marginal tables. `data_fusion.py::multi_study_fusion` maps `FusionDataset` descriptors into those source domains, then returns `FusionResult` with a boolean `is_identified`, formula, refs, required interventions, proof-step names, and warning strings. Although `FusionDataset` has `n_obs` and `quality_score`, those are not forwarded to mZ-ID. No panel content, shared cohort map, regime, evidence edition, or freshness is carried. This inspected route cannot test empirical compatibility or detect a stale panel.

One source-level concern remains. `_prune_source_domains` uses first-fit c-component coverage and drops later domains that add no new component. `test_mz_identification_domain_ties.py::_run` monkeypatches pruning away and stubs `z_id_algorithm`, so it does not exercise that stock path. Source inspection indicates pruning can suppress the later top-ranked disagreement branch. I did not execute the path, so this is a review concern rather than a verified wrong result.

## Three panels with agreeing overlaps and no common law

Assume all panels describe the same binary variables, population, period, and regime.

| Panel | Nonzero cells |
| --- | --- |
| `P(A,B)` | `00: 1/2`, `11: 1/2` |
| `P(B,C)` | `00: 1/2`, `11: 1/2` |
| `P(A,C)` | `01: 1/2`, `10: 1/2` |

Every shared one-variable marginal is fair. A common joint law would need `A=B` and `B=C` almost surely, which forces `A=C`; the last panel requires `A≠C`. Each pair has a joint completion, while all three do not. The negative control changes only `P(A,C)` to `00: 1/2`, `11: 1/2`. Then `P(000)=P(111)=1/2` is a common witness. If `P(A,C)` is missing or stale, the active pair is completable but full-set compatibility is unresolved. Keep the older result historical and the current check incomplete.

Gresele et al. define the structural causal marginal problem over marginal SCMs on overlapping variable sets and require a joint SCM whose marginal causal models agree counterfactually. Their Boolean example puts response-function masses in a linear feasible polytope and bounds queries over it. They explicitly distinguish this partial identification problem from transportability and data fusion. [Gresele et al., ICML 2022, §§3 and 6](https://proceedings.mlr.press/v162/gresele22a/gresele22a.pdf#page=4)

## Compatible panels do not imply a point effect

Gresele’s worked example has compatible `P(X,Z)` and `P(Y,Z)` panels with `X ⟂ Z`, `P(Y=0,Z=1)=0`, `P(Z=1)=1/2`, and `θ=P(Y=1)=3/4`. Both panels admit a common SCM, yet `λX∈[1−θ,1/2]=[1/4,1/2]`. The paper defines counterfactual influence `γ=1−2λX`, leaving `γ∈[0,1/2]`. Thus common-law compatibility does not point-identify this effect. The author code’s `get_linear_prog_bounds` builds the joint constraints and calls `scipy.optimize.linprog`; `figure_3_a.ipynb` provides a matching parameter sweep. I read both without execution. The repository README describes research-reproduction notebooks and asks for Python 3.6, so it is a reference implementation. [Gresele et al., worked example](https://proceedings.mlr.press/v162/gresele22a/gresele22a.pdf#page=5), [`get_linear_prog_bounds`](https://github.com/lgresele/structural-causal-marginal/blob/main/module.py#L941-L1068), [`figure_3_a.ipynb`](https://github.com/lgresele/structural-causal-marginal/blob/main/figure_3_a.ipynb#L34-L80)

## Recommendation and discriminator

mZ-transportability defines source and target domains, selection nodes for suspected mechanism differences, and intervention availability. Its completeness result asks whether a target query has a transport formula under those graphical inputs. It does not certify that panels from unlike populations or regimes share a joint law. Bind population, regime, and sampling design to each panel before comparing overlaps. [Bareinboim and Pearl, mZ-transportability completeness](https://ftp.cs.ucla.edu/pub/stat_ser/r443.pdf#page=1), [Bareinboim and Pearl, data-fusion design](https://pmc.ncbi.nlm.nih.gov/articles/PMC4941504/)

Two approaches compete. Merge graph identification and empirical compatibility into one pass, or preserve mZ-ID’s query meaning and add a finite-support compatibility check at the data-fusion owner. Prefer the second. Bind variable mapping, cohort, target population, time, regime or intervention, denominator, weights, edition, source refs, and currentness. For categorical support, reuse the response-function or atom LP pattern and return a feasible joint witness or incompatibility certificate. Sampling uncertainty needs bounded constraints. The compatibility result remains candidate evidence and carries no publication authority. [Bareinboim and Pearl, meta-transportability](https://proceedings.mlr.press/v31/bareinboim13a.html)

A distinguishing replay sends the contradictory triad, the compatible control, Gresele’s compatible-but-nonunique case, and a missing or stale third panel through a fresh data-fusion read. Expected outcomes are infeasible, feasible, feasible with a nonpoint counterfactual range, and incomplete. Changing only a shared vehicle capacity changes resource feasibility while leaving panel outcomes fixed. Changing a panel’s pair dependence changes compatibility while leaving the resource cap fixed. A stale panel never narrows a current bound.

Pattern pass: P02/P04/P05/P10/P14/P19/P21/P35. Empirical panel compatibility is `absent/unallocated` on this inspected route; its boolean status cannot represent compatibility or freshness. Physical capacity remains a separate design calculation. Earlier `feasible-00.md` covers joint scenario obligations, `feasible-05.md` a narrower finite-support LP, `reconciliation-06.md` joint forecast paths, and `indistinguishable-01.md` counterfactual ambiguity under equal lower-rung laws. This case adds an incompatible panel cycle and traces it through mZ-ID. No product test, solver, or experiment was run.
