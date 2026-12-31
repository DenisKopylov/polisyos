# Can a Z-only experiment support a target policy effect?

## Decision

Reuse the canonical single-source mZ path only when selected factors match the interventions and populations actually supplied. Keep the direct Z-transport candidate for selection on Z; fail closed on selection into Y unless a separate target-only identification route is proved. Extend `id_engine/transport.py` and `ir/analytics/estimand.py`. Bind the actual `do(Z)` source artifact, target observational reference, and graph/query version before this result can affect a policy claim.

## Diagram and numeric discriminator

Use the shared graph `Z → X → Y` and `Z → Y`, with selection `S_Z → Z` only. The source can randomize Z, not X; the target is observational. Let `P*(Z=1)=0.75`. The source `do(Z=z)` experiments report:

| z | `P_s(X=1 | do(Z=z))` | `P_s(Y=1 | X=0, do(Z=z))` | `P_s(Y=1 | X=1, do(Z=z))` |
|---|---:|---:|---:|
| 0 | .25 | .10 | .30 |
| 1 | .75 | .40 | .60 |

Standardizing these source responses by target `P*(Z)` gives target risks under `do(X=0)` of `.25(.10)+.75(.40)=.325` and under `do(X=1)` of `.25(.30)+.75(.60)=.525`, a risk difference of `.20`. This depends on the real Z intervention and target Z distribution, not an overlap score or HTE label. The original z-identifiability paper derives `P(Y|X,do(Z))=P(Y,X|do(Z))/P(X|do(Z))` and warns that ordinary ID on a mutilated graph is insufficient ([Bareinboim and Pearl, “Causal Inference by Surrogate Experiments: z-Identifiability”](https://ftp.cs.ucla.edu/pub/stat_ser/r397.pdf#page=1)). Selection arrows mark possibly changed mechanisms; absence of `S_Y` is the invariance assumption for these outcome factors ([Bareinboim and Pearl, “Transportability of Causal Effects: Completeness Results”](https://ftp.cs.ucla.edu/pub/stat_ser/r390-L.pdf)).

Move selection to `S_Y → Y` and lower target risks for `X=1` to `.20` at `z=0` and `.50` at `z=1`, holding `X=0` responses and `P*(Z)` fixed. Target risks become .325 and .425, so the true effect is .10; source reuse overstates by .10. Full target observations may identify this directly under the stated DAG, but that must be a separately sourced target-only result. Negative control: move selection to `S_X → X` and change source propensities from .25/.75 to .80/.20, keeping outcome conditionals fixed. The effect should stay .20 because `do(X)` cuts that mechanism. If target `z=1` weight or source `do(Z=1)` response is missing, return a limitation or bounds.

## Existing PolicyOS path

Confirmed: `mz_id_algorithm()` sends one `SourceDomainSpec` with S and Z through `augment_with_s_nodes()` and then `z_id_algorithm()` in `foundry/methods/catalog/causal/id_engine/transport.py`. S augmentation creates synthetic `S_<variable>` graph parents. Z-ID tries `_z_transport_direct_pass()`, then ordinary ID on the augmented graph; its fallback `available_vars` includes graph nodes. Inference: if direct transport rejects an uncut `S_Y → Y` path, fallback ID may request a distribution over synthetic `S_Y`, which is not source data. This is a risk from the call path, not an observed runtime failure.

A confirmed AST mismatch is in `make_z_transport_estimand()` (`ir/analytics/estimand.py`): its experimental `DistributionRef` conditions on `(X,*Z)` and sets `intervention_set=(X,)`, although this case has source `do(Z)` only; target `P*(Z)` is bound to literal `"target"`. `test_z_transport_estimand.py` pins the do(X) field. `multi_study_fusion()` returns formula, required refs, selected intervention names and warnings, but only proof-rule names in `FusionResult`; `DataFusionEngine.pure_step()` serializes it. The normal resolver persists a different `TransportabilityResult` via `resolve_transport.py::_run_transport_solver`; `decision_packet/causal_sections.py::_build_transportability_summary` reads that result. No bridge from this one-source mZ result into that lifecycle was found. Relative to that consumer it is `implemented_but_not_orchestrated`; the S_Y/do(Z) semantic test is `semantic_test_missing`. The method output remains a candidate, not authority.

This is distinct from `worldjoint-00`’s multi-source pruning/tie issue and `worldjoint-06`’s context-specific branch reuse: here there is one source and a global selection target. `followup.md` and `interactions/versions-00.md` already bind intervention, population and version identity, but do not settle this factor’s bindings. The multi-domain generalization is not evidence for this one-source case ([Bareinboim and Pearl, “Meta-Transportability of Causal Effects”](https://proceedings.mlr.press/v31/bareinboim13a.html)).

## Recommendation and acceptance signal

Prefer extending the existing causal owner over admitting synthetic S nodes as ordinary ID data. Proposed semantic test: one source descriptor with `selection_bias_vars=("Z",)` and `available_interventions=("Z",)` must bind a real `do(Z)` source factor and target `P*(Z)` reference and recover .20. Move S to Y and change only the target outcome mechanism: withhold the source-only formula; expose any target-only answer under its own reference. Move S to X and change propensity: preserve .20. Remove either required z cell: limit or reject. Read the status and factor refs at the consumer. This test was not run.

Pattern pass: P01/P02 bridge, P03 proof surface, P05 authority, P10/P38 semantic adequacy, P32/P37 resolved refs and gate predicates. Falsifier: a live consumer path recomputes the factor from resolved source `do(Z)` evidence, binds target evidence, excludes synthetic S observations, and visibly refuses the changed-Y case. The limited-experiment result establishes that intervention availability matters; the multi-domain extension does not remove that requirement ([Bareinboim and Pearl, “Causal Transportability with Limited Experiments”](https://doi.org/10.1609/aaai.v27i1.8692)).
