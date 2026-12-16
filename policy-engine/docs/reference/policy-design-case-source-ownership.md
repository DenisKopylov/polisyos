---
title: Policy Design Case Source Ownership
status: active
owner: team-policyos-runtime
created: 2026-05-22
source_research_plan: ../plans/active/POLICYOS_UNIVERSAL_POLICY_DESIGN_CASE_RESEARCH_PLAN.md
source_synthesis: ../backlog/universal-policy-design-case-research-results-consolidation.md
raw_research_ledger: ../research/universal-policy-design/deep-research-reports-105-146-combined.md
implementation_plan: ../plans/active/POLICYOS_UNIVERSAL_POLICY_DESIGN_CASE_IMPLEMENTATION_PLAN.md
failure_patterns: policy-design-case-failure-patterns.md
evidence_paths: policy-design-case-evidence-paths.md
operator_guide: policy-design-case-operator-guide.md
rollout_runbook: ../runbooks/policy-design-case-rollout-rollback.md
---

# Policy Design Case Source Ownership

Owner: `team-policyos-runtime`
Source of truth: `docs/plans/active/POLICYOS_UNIVERSAL_POLICY_DESIGN_CASE_RESEARCH_PLAN.md`, `docs/backlog/universal-policy-design-case-research-results-consolidation.md`, `docs/research/universal-policy-design/deep-research-reports-105-146-combined.md`, and `docs/plans/active/POLICYOS_UNIVERSAL_POLICY_DESIGN_CASE_IMPLEMENTATION_PLAN.md`

The original W0.G review covered selected source and test files at
`bafca83bff9ff49eef1466bc491a8420b5cd1dbb` and this page at
`c35222b3dcf103338175cf300c5fe9487e6416f3`. The runtime map below follows
specific producers and readers. Each row identifies the limit of that evidence.

This page is the W0.G source-ownership surface for the universal Policy Design
Case program. It records the repo-owned chain from raw research to normalized
synthesis, research tasks, implementation gates, ADRs, and public docs
navigation.

The point is not archival neatness. Later C/E/P tasks must be able to cite a
repository path, owner, authority boundary, and verification path instead of a
local Downloads file, chat note, or unstaged workspace scratchpad.

## Canonical Source Chain

| Layer | Repo-owned path | Owner | Authority boundary | Consumers |
| --- | --- | --- | --- | --- |
| Raw research ledger | `docs/research/universal-policy-design/deep-research-reports-105-146-combined.md` | `team-policy-design-research` | Historical source detail only; not the normalized engineering authority. | Synthesis, detail checks, future audit of research provenance. |
| Normalized synthesis | `docs/backlog/universal-policy-design-case-research-results-consolidation.md` | `team-policyos` | Controlling normalized summary for C0-C41 findings and decision backlog. | Research plan, implementation plan, ADR authors, Wave 0 gates. |
| Research plan | `docs/plans/active/POLICYOS_UNIVERSAL_POLICY_DESIGN_CASE_RESEARCH_PLAN.md` | `team-policy-design-research` | Research-task contract and conceptual gate map; not runtime code authority. | Implementation plan, E task handoff, remaining research backlog. |
| Implementation plan | `docs/plans/active/POLICYOS_UNIVERSAL_POLICY_DESIGN_CASE_IMPLEMENTATION_PLAN.md` | `team-policyos-runtime` | Engineering sequencing and wave gates; not runtime evidence. | Wave work, I0-I6 integration barriers, validation ladder. |
| Failure-pattern register | `docs/reference/policy-design-case-failure-patterns.md` | `team-policyos-runtime` | Shared anti-pattern lens and missing-state labels. | Plans, ADRs, reviews, closeout summaries. |
| ADR corpus | `docs/adr/index.md`, `docs/adr/index.toml`, and `docs/adr/**` | `team-policyos-runtime` | Structural decision authority. ADRs can ratify boundaries; they cannot replace producer evidence. | Gated implementation tasks, review, docs and runbook updates. |
| Fast-track Wave 0 ADRs | `docs/adr/0166-evidence-acquisition-decision-boundaries.md`, `docs/adr/0167-participation-legitimacy-matrix.md`, `docs/adr/0168-legal-hierarchy-and-competence.md`, `docs/adr/0169-bounded-liveness-and-runtime-escalation.md`, `docs/adr/0170-contestability-and-recourse-boundaries.md`, `docs/adr/0171-review-effectiveness-telemetry-advisory-first.md` | `team-policyos-runtime` | Ratified structural boundaries for acquisition, participation, legal competence, bounded liveness, contestability/recourse, and review telemetry. | Wave 0 gates, E4/E5/E9/E10/E15/E16/E17/E19/E22 planning, W0.H structural ADR registry. |
| Structural ADR registry | `docs/reference/policy-design-case-structural-adr-registry.md` | `team-policyos-runtime` | W0.H decision-source map from every C0-C41 structural decision to existing ADR, fast-track ADR, named new ADR blocker, or explicit `no_adr_required` rationale. | Wave 0 exit, I0 traceability, E23/E24 docs gates, ADR authors, implementation reviewers. |
| Evidence path ledger | `docs/reference/policy-design-case-evidence-paths.md` | `team-policyos-runtime` | W1.E canonical paths for raw sources, synthesis, ADR authority, validation commands, command evidence, and closeout notes. | W1 exit, E23 docs gates, operators, closeout authors, W5.E runbook authors. |
| Operator guide | `docs/reference/policy-design-case-operator-guide.md` | `team-policyos-runtime` | W5.E operator lookup for ADRs, system-design decision indexes, public evidence paths, tuned-parameter owners, validation ladders, capability evidence, and rollout/rollback procedures. | Operators, release reviewers, W5/W6 closeout authors, future agents. |
| Rollout and rollback runbook | `docs/runbooks/policy-design-case-rollout-rollback.md` | `@platform-owners` with `team-policyos-runtime` | W5.E procedure for promotion, hold, rollback, kill-switch, tuned-config downgrade, evidence preservation, and closeout-note recording. | Operators, incident commanders, release owners, governance reviewers. |
| Docs index | `docs/reference/index.md` and `docs/reference/documentation-inventory.md` | `@docs-owners` | Discoverability and operations routing. | Future agents, maintainers, operators, docs gates. |

## Runtime Ownership And Handoffs

Paths below start at `src/polisyos/`. Read a row as a route for a particular
question. A compiler can own a requirement while another component owns
whether it is satisfied. The rows cover separate workflows.

### From intent to simulation

The NL pipeline's `_store_bundle` takes the formalizer or Fabric result and
uses `ir/trinity/loaders.py::persist_trinity_bundle_artifact`. The three
owners below share one `ir.trinity_bundle` v1 body. The selected manifest
profile binds the variant's preflight input. In
`scientist/orchestration/workflows/builder.py`,
`run_policy_verified_workflow` pins the input before simulation.

| Meaning and contract owner | Producer and consumer | Observable result and limit |
| --- | --- | --- |
| Objective, `ir/governance/problem_frame.py::ProblemFrame` | The formalizer supplies objectives. `_candidate_search_payload` and `_build_runtime_simulation_metrics` read them. | Inspect the stored frame and candidate metrics. A draft default objective has no requester mandate. |
| Direct edit, `ir/governance/policy_spec.py::PolicySpec` | The formalizer maps interventions to parameters. Hierarchical search consumes the policy ID and the runtime metrics reader consumes the interventions. | Inspect the stored specification and proposed options. A generated intervention remains a candidate. |
| Prediction setup, `ir/model_layer/model_spec.py::ModelSpec` | The selected input carries assumptions and a data reference. `BindFoundryInputsNode.execute` checks the body and snapshot before emitting bindings. | Reopen the input bindings or inspect the refusal event. A placeholder snapshot cannot establish data provenance. |

The stage above describes transport of a selected input. A positive example
in `tests/unit/scientist/policy_design/test_policy_verified_workflow_e2e.py`
supplies the triple directly and uses synthetic legal material. An argument
alone cannot replace the missing workflow input. A type and manifest alone
cannot replace the stored bytes.

### From facets to requirements

| Semantic owner and producer | Artifact and reader | Surface or missing step |
| --- | --- | --- |
| `policy_grammar` · `PolicyGrammarCompiler.compile` | `UniversalPolicyDesignCase` holds the compiled facets. `compile_and_persist` and `load_universal_policy_design_case` provide CAS round trips. `facet_snapshots_for_obligation_graph` checks the case before handoff. | Inspect the case audit surface. An explicit empty action list blocks the graph even when prose names an instrument. |
| `obligation_rules/catalog.py` · `govern_rule_candidate` and `build_seed_obligation_rule_catalog` | `select_governed_rules` supplies rule snapshots for the compiler. A proposal cannot appoint its own rule. | `governed_rule_catalog_public_surface` is a reader. The seed path below uses an in-memory catalog. A separately persisted catalog on that path is `artifact_missing`. |
| `obligation_graph` · `compile_obligation_graph` | `DataRequirementCompiler.compile_obligation_basis` combines the two inputs above. The graph keeps candidates, bundles and the bounded frontier. `compile_for_scenario` consumes that basis. | `obligation_graph_audit_surface` describes visibility. A durable standalone graph on this path is `artifact_missing`. A hidden obligation remains unresolved. |
| `data_requirement/compiler.py` · `DataRequirementCompiler.compile_for_scenario` | The generation cycle's `_n7_data_requirement_basis_with_report` requests the claim-bound demand. `plan_selected_model_input_routing` persists the compilation report and routes selected inputs. | `read_model_input_routing_report` supports inspection. Demand alone establishes neither data availability nor admissibility. |
| `legal_requirement` · `compile_legal_authority_requirements` | Lex `normpack/legal_authority.py::build_legal_authority_report` consumes the specs and grades each claim segment. The direct route embeds the requirements in the report. | Inspect `claim_legal_anchors` and rejected references. Independent source-relation verification remains `verification_missing`. |
| `method_requirement` · `compile_method_validity_requirements` | Scientist `compile_method_requirements_for_claims` can project requirements to a research DAG node. Foundry `select_method_candidates_for_requirements` consumes method requirements. | Inspect candidate selection and method validation separately. Automatic invocation of this Scientist helper in a production workflow is `bridge_missing`. |

### From an estimate to a reader

| Semantic owner and producer | Artifact and reader | Surface or missing step |
| --- | --- | --- |
| Foundry method execution and `ir/analytics/causal.py::CausalEffectReport` | `RunCausalEvaluationNode` persists the report via `persist_causal_effect_report` and records the reference in workflow state. `TransportabilityRequiredPass.validate` reads the result or the report. | The pass and export preserve a review requirement even for an identified transport result. `foundry/agent_sim/world/world.py::SyntheticWorld` owns experimental samples and truth for that simulation only. |
| Claims custody, `scientist/evidence/claims/head_index.py::ClaimLedgerOwnerPort` | The causal node calls `persist_candidate_ledger`. Issuance requires `prepare_initial_ledger` and `finalize_initial_root`. `resolve_current_for_packet` checks the current head for readers. | Inspect the packet-bound projection or non-receipt. The evidence README records an empty production appointment slot. A candidate write cannot supply it. |
| Audience projection, `scientist/publishing/publisher.py` | `compile_decision_grade_export` and `persist_decision_grade_export` bind the audience and evidence. `DecisionCard.from_decision_grade_export` and the runtime inspector consume the projection. | Compare the API preview, Markdown and current card. A signed historical payload may remain valid as history while its replacement is withdrawn. Internal approval grants no action. |

Check import directions in `architecture/imports/policy.toml` and exposure in
`architecture/public_surface/contract.toml`. Semantic code ownership does not
appoint an organizational owner. `architecture/packages/boundaries.toml` lists
`policy_grammar`, `data_requirement` and `legal_requirement` as unappointed.
The grammar README's short module names resolve under `policy_grammar/_impl/`.
Prefer the existing package entrypoints. Internal graph inspection does not
require a new public facade.

## Repo Path Rule

All critical Policy Design Case source references must use repository-relative
paths under `docs/`, `src/`, `tests/`, `architecture/`, `schemas/`,
`packages/`, or `apps/`.

Do not use local-only source paths such as home-directory Downloads paths,
absolute workstation paths, browser tab notes, or temporary chat/workspace
notes as a critical implementation source. `_build/.tmp/` may hold command
output while a task is in progress, but accepted summaries, gates, and
traceability records must point back to repo-owned paths.

Raw research citations embedded inside the ledger remain historical source
detail. They are not enough for implementation authority unless they are
normalized through the synthesis or ratified by an ADR.

## C/E/P And Gate Traceability

| Ref | Source ownership role | Gate or consumer |
| --- | --- | --- |
| `C0` | Capability baseline and canonical paths start from repo-owned source and canonical module anchors. | `W0.G`, `W1.A`, `W1.E` |
| `C27` | Implementation readiness depends on ADRs, source traceability, and validation ladder paths. | `W0.H`, `E23`, `E24` |
| `E23` | Documentation, ADRs, runbooks, and public evidence paths keep source ownership durable. | `W0.G`, `W1.E`, `W5.E` |
| `E24` | Final implementation plan and validation ladder must cite repo-owned research and ADR sources. | `W0.G`, Wave 6 |
| `P03` | External/docs surfaces must expose what the system knows, including source provenance. | Docs index and documentation inventory |
| `P06` | Canonical ownership ambiguity is closed by repo paths and generated/indexed ADR surfaces. | W0.G source chain and source-ownership test |
| `P13` | Governance remains proportional by keeping W0.G to path ownership, authority boundaries, and a narrow regression check. | `W1.E` and `W5.E` continue deeper docs/runbook work |
| `P15` | LLM or raw-draft content remains candidate/detail until normalized or ratified. | Synthesis and ADR authority boundaries |
| `I0` | ADR/source traceability proves raw source, synthesis, C/E/P ids, and gated tasks are queryable. | Wave 0 exit |
| `W0.G` | This page, source-chain front matter, docs index links, and regression test make source ownership explicit. | `tests/repo_quality/tools/test_policy_design_case_source_ownership.py` |
| `W0.H` | `docs/reference/policy-design-case-structural-adr-registry.md` prevents C0-C41 structural decisions from being silently baked into implementation tables without ADR authority or explicit no-ADR rationale. | `tests/repo_quality/tools/test_policy_design_case_structural_adr_registry.py` |
| `W1.E` | `docs/reference/policy-design-case-evidence-paths.md` prevents command evidence and closeout notes from drifting into local files, hidden notebooks, or social memory. | `tests/repo_quality/tools/test_policy_design_case_documentation_paths.py` |
| `W5.E` | `docs/reference/policy-design-case-operator-guide.md` and `docs/runbooks/policy-design-case-rollout-rollback.md` make ADR lookup, system-design decision context, tuned owners, validation ladders, capability evidence, and rollout/rollback paths operationally durable. | `tests/repo_quality/tools/test_policy_design_case_w5e_docs_runbooks.py` |

## Pattern Pass

Relevant patterns: `P03`, `P06`, `P13`, and `P15`.

Existing anti-pattern found: the raw ledger intentionally preserves historical
research notes, including places where an earlier research pass could not see
the current repo state. If future implementation cites those notes directly as
authority, that becomes P06 ownership ambiguity and can become P15 candidate
laundering.

Target correct pattern: raw detail stays repo-owned but subordinate to the
normalized synthesis, implementation plan, ADR index, this source ownership
surface, and the W1.E evidence-path ledger.

Capability reality for W0.G:

| Capability element | W0.G proof |
| --- | --- |
| Typed artifact/contract | This source-ownership reference page and source-chain front matter in the linked plans. |
| Producer | Docs/source owners maintain the source chain through repo docs and ADR generation. |
| Persisted artifact/event | Source chain is persisted under `docs/reference/`, `docs/research/`, `docs/backlog/`, `docs/plans/active/`, and `docs/adr/`. |
| Orchestration bridge | Research plan, synthesis, implementation plan, fast-track ADRs, docs index, and documentation inventory cross-link the same repo paths. |
| Consumer | Wave 0 exit, I0, E23, E24, future ADR authors, future implementers, and docs reviewers. |
| Verification | `tests/repo_quality/tools/test_policy_design_case_source_ownership.py` checks required repo paths, cross-links, forbidden local path patterns, and C/E/P/I0/W0.G coverage. |
| Surface | `docs/reference/index.md` and `docs/reference/documentation-inventory.md` expose this page. |
| Negative/e2e semantic test | The regression test rejects local download-directory or workstation paths and missing source-chain links in the canonical W0.G documents. |

Missing capability labels after this phase: none for source ownership itself.
Runtime PDC capabilities remain governed by their own phase labels and cannot
borrow authority from this docs surface.

## Maintenance Rule

When a future ADR, plan, runbook, or closeout summary cites universal Policy
Design Case research, it should cite the repo path at the correct layer:

1. Use the synthesis for normalized findings.
2. Use the raw ledger only for source-detail audits.
3. Use the research plan for C task intent.
4. Use the implementation plan for E task sequencing and gates.
5. Use ADRs for ratified structural decisions.
6. Use this page when the question is source ownership itself.
7. Use `docs/reference/policy-design-case-evidence-paths.md` when the question
   is command evidence, validation command placement, or closeout note paths.
8. Use `docs/reference/policy-design-case-operator-guide.md` when the question
   is how an operator finds ADRs, tuned owners, capability evidence, validation
   ladders, and rollout or rollback procedures.
9. Use `docs/runbooks/policy-design-case-rollout-rollback.md` when the question
   is a concrete promotion, hold, rollback, or kill-switch action.
