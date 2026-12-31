# Equal peer counts can hide different receiving-edge mechanisms

Candidate research. The numerical example is not empirical. No product test or trial was run.

## Decision

Should an effect learned under source saturation be reused for a target profile with the same treated-peer fraction but different edge roles? Bind a candidate effect to its exposure map, edge-role meaning, graph vintage, assignment law, target population, outcome and window. If source assignments never vary the relevant roles, retain only the supported source average and mark the target profile `not_established` or `limited`. This extends `../interactions/versions-03.md`’s saturation contrast and `worldjoint-04.md`’s compatibility check by holding both fixed.

## Local path and research evidence

`NetworkCausalData` (`policy-engine/src/polisyos/foundry/methods/catalog/causal/protocols.py:1424`) accepts adjacency, cluster, coordinate or bipartite inputs, but no typed edge role, graph vintage or assignment-probability field. `interference_effect` dispatches to `NetworkAIPWEstimator.pure_step` and `_run_network_aipw` (`policy-engine/src/polisyos/foundry/methods/catalog/causal/causal_engine/sensitivity.py:865`, `policy-engine/src/polisyos/foundry/methods/catalog/causal/interference/api.py:411` and `policy-engine/src/polisyos/foundry/methods/catalog/causal/interference/estimation.py:2395`). `_network_exposure` reduces treatment and adjacency to a mean, count or any-neighbor value (`policy-engine/src/polisyos/foundry/methods/catalog/causal/interference/estimation.py:128`). Sparse-stratum fallback is already covered in `spillovers-05.md`. This case isolates edge role. `_run_network_aipw` then bins exposure into high and low strata.

The existing gate returns `oracle_needed` for cross-unit edges without a policy-bound exposure law. Its test asserts this refusal (`policy-engine/src/polisyos/foundry/methods/catalog/causal/interference/identification.py:2200` and `policy-engine/tests/unit/foundry/methods/catalog/causal/test_interference_identification.py:131`). `InterferenceIntervention.exposure_map_ref` is typed, while its ID backend reports no owned map resolver or assignment-law producer (`policy-engine/src/polisyos/ir/analytics/interventions.py:419` and `policy-engine/src/polisyos/foundry/methods/catalog/causal/causal_engine/identification.py:1780`). The guard is real. The role-specific target law remains unestablished.

Aronow and Samii jointly specify assignment, exposure mapping and estimand. Their map can include peer traits and network hops, but a very fine map can exhaust exposure support. A graph label alone cannot establish target validity ([2017 article, §§3 and 11](https://doi.org/10.1214/16-AOAS1005)). In Paluck, Shepherd and Aronow’s randomized 56-school study, exposure to treated social-referent seeds shifted perceived norms more than exposure to other seeds. The study found no significant peer-to-peer disciplinary effect. Response depended on edge role and outcome in this population ([field study, exposure groups and findings](https://doi.org/10.1073/pnas.1514483113)).

Hudgens and Halloran allow within-group interference under partial interference and require separated groups. Their design does not establish cross-boundary portability ([2008 article](https://doi.org/10.1198/016214508000000292)). Sävje, Aronow and Hudgens offer a competing generalized ATE that averages over unknown spillovers under limited interference. That fits an average outcome target, while a role-specific rollout contrast still needs a defined exposure map ([2021 article](https://doi.org/10.1214/20-AOS1973)).

The examined OSS `make_exposure_map_AS` computes peer exposure from adjacency and treatment. First-hop conditions use own treatment and any treated peer. The second-hop map adds an any-treated two-hop condition. Its square-lattice example implements a chosen map without edge roles ([function and example](https://github.com/szonszein/interference/blob/master/R/make_exposure_map_AS.R#L465-L517)).

## Finite counterexample

Let focal receiver `R` have peer `L` inside its boundary and peer `B` across a boundary. The source design assigns `(T_L,T_B)=(0,0)` or `(1,1)`, each with probability 1/2. It independently randomizes `T_R` with probability 1/2. Both candidate worlds use this same assignment law. Hold other outcome equations and covariates equal.

| World | Focal outcome |
| --- | --- |
| `M_L` | `Y_R = 10 + 2 T_R + 4 T_L` |
| `M_B` | `Y_R = 10 + 2 T_R + 4 T_B` |

Every source-supported assignment gives identical outcomes because `T_L=T_B`. The target baseline `(T_R,T_L,T_B)=(0,0,0)` gives 10 in either world. At target saturation `g=(T_L+T_B)/2=0.5`, treating `L` gives 14 under `M_L` and 10 under `M_B`. Treating `B` gives 10 under `M_L` and 14 under `M_B`. Source law, baseline, degree and saturation match. Target response differs. An observed graph/report does not reveal the active law without role-specific assignment variation and outcomes.

## Discriminator, controls and boundary

A saturation-only map is cheaper and can support a broad average. A role-aware map needs a randomized peer-role arm and a current edge basis. Recommend it when the policy choice depends on a particular boundary role. Within the same target sites, hold focal assignment, receiver roster, peer count and calendar window fixed. Randomize whether `L` or `B` is treated, record assignment probabilities and receipt times, then estimate both contrasts on the same outcome. Population covariate shift can explain differences between sites, but cannot alone explain a difference between randomized role profiles within the same sites. Observational role comparisons leave that rival open.

For P37, recompute exposure from the assignment log and versioned graph. Independently reconcile edge role and graph vintage to a dated second source. If completeness or roles are only institutionally supplied or remain `not_established`, cap the profile result. Replay with a stale or partial graph that omits `B`: affected rows must become limited instead of zero-exposure. Permuting stable node labels should preserve the result. A pre-treatment outcome is the negative control and should not move with randomized peer-role assignment.

`JointSimulationRequest` carries intervention atoms, outcomes, horizon, baseline and an optional `CouplingGraph` (`policy-engine/src/polisyos/runtime/quality/joint_simulation_horizon.py:656`), whose type describes design modules and interaction edges (`policy-engine/src/polisyos/runtime/quality/design_axes/coupling_composition.py:221`). The inspected spatio-temporal world template uses normalized line adjacency on prior-period state (`policy-engine/src/polisyos/foundry/agent_sim/world/templates/spatio_temporal.py:35`). These owners do not bind a recipient edge map and assignment law to `NetworkInterferenceReport`. For this profile, `producer_missing`, `bridge_missing` and `semantic_test_missing` apply. The broader cross-unit gate already fails closed. Patterns P02, P08, P10, P17, P37 and P38 apply. The result remains candidate evidence with no publication authority.

Practical consequence: report a target-profile limitation until a cross-boundary role assignment has support and a current reconciled map. The recommendation is falsified if an existing consumer already binds and replays edge roles and assignments, or if a precise same-population randomized role swap leaves the policy-relevant outcome unchanged. Proposed replays were not run.
