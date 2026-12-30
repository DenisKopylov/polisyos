# Scientist Policy Design

This package contains Scientist-side policy design helpers for formulation,
critique, search, translation, and adversarial review. Runtime authority remains
outside this package: outputs here are candidate or analytic material until
they are bound by governed runtime-quality producers and closeout gates.
The `polisyos.scientist.policy_design` package facade is the supported import path for policy candidate schemas, builders, and `derive_phase2_parameter_bounds()`. The latter is the same owner function defined in `search.py`. LLM-authored values remain candidate-grade until grounded and separately admitted.

The same facade exposes `load_replayable_audit_bundle(store, ref)` for a
selected audit artifact. Runtime also checks the returned run identity
before using the bundle for local eligibility. Admission of the underlying
evidence stays with the output owner.

For a scoped policy translator call, `materialize_translator_inputs(store, bundle)`
persists the exact six known input roles as selected CAS views, recording absence of an
optional implementation plan. Pass the returned `TranslatorMaterialization` to
`PolicyTranslatorWorker.translate_async(..., materialization=...)` or its persist
variant to attempt reuse under the current factory owner. The cache rereads those
views and binds them to the actual prepared plain-completion request; the independent
authorizer still decides current access. A missing or mismatched view leaves the call
physical-only. Materialization is neither permission nor authority for the brief.

## Comparing declared groups

Use `scientist.agent.formalizer_composition.formalize_candidate_group` for a
draft whose complete membership, relation and exact source span were supplied
by a caller. The span locates text. Its meaning remains a candidate assertion.
An `all_of` option keeps the full draft. A `one_of` option contains one action
and shares the problem, policy context and model basis with its siblings.

Use the policy design facade to call `persist_program_group` with the selected
data snapshot and registry profiles. Compare `read_program_options` against the
original source, draft and relation. Pass the entire membership of one option
to `select_program_for_analysis` to obtain an ordinary candidate reference.
The group ID identifies the declaration. The selected artifact reference binds
the actual formalization and its inputs. Selection grants no publishing or
deployment authority.

## Local policy comparisons

Use the installed `polisyos scientist` commands with a selected `--cas-root`.
Requests and readback references use JSON files. An exact artifact reference
from a result can be saved separately for replay.

| Command | Result |
|---|---|
| `search-measured-policy --request` or `--read` | Cohort measurements, hard constraint results and conditional alternatives from the selected search scope. |
| `compare-current-policy --request` or `--read`, with `--trust` | Verified local rule and journal basis, execution differences, coverage limits and candidate amendments. |
| `compare-policy-history --request` or `--read`, with `--trust` | Replayed observation cut and paired prospective comparisons across selected periods. |
| `compare-policy-values --request` or `--basis-ref`, with `--case-id` and `--scope-ref` | Feasible frontier, group outcomes, sensitivity and the current scope of any separately authorized preference. |
| `n5-compare-models --conditional-request` or `--read-conditional` | Conditional outcomes, surviving evidence branches and the costs of a distinguishing observation. |

The issuer trust for policy comparisons comes from the operator's `--trust`
configuration. Authorized value preferences require separate `--trust-config`
and an exact `--authorization-ref`. These local outputs carry their own
candidate, authorization and evidence limits.

## Local design search

These `polisyos scientist` commands accept one `--request` or `--read` JSON file.
Use `--cas-root` to select the artifact store. Save the exact result reference
for subsequent reads and dependent commands.

| Command | Result |
|---|---|
| `generate-policy-candidates` with `--trust` | Candidate mechanisms for the selected framing, with source and duplicate dispositions. |
| `search-policy-designs` with `--trust` | Observed frontier, required model completions, unresolved branches and measured trial costs. |
| `replay-design-feedback` with `--trust` | Scoped changes and remaining questions from a selected objection, alongside the previous design. |
| `reach-policy-target` | Best observed result, supported reachability bound and the scope of any candidate adjustment. |
| `compare-policy-stress` | Group outcomes under coupled shocks, conditional choices and switching costs. |
| `search-scale` | Reconciliation of generated identities, scheduled work, native trials and the served frontier. |

Prepare the exact objection for detached signing with
`python -m polisyos.runtime.quality.design_feedback --cas-root CAS --objection OBJECTION.json`.
The appointed reviewer signs the selected reference through CAS. Use that
reference as `objection_ref` in `replay-design-feedback` and supply the trust
configuration for the case.

## Scheduled candidate costs

A candidate with periodized costs must have a matching capacity schedule
before the candidate-to-Trinity handoff or a hierarchical search trial can
enter compilation. Weekly, monthly, quarterly and yearly allocations use
their declared period indexes. The shared check sums overlapping loads by
capacity kind, party and period unit and matches the currency and nominal
year. It keeps resource costs and fiscal transfers distinct. Missing input
or a capacity overrun leaves a candidate readable and blocks the handoff.

This check establishes consistency of the selected candidate's monetary
assumptions. Operational throughput, staff availability, the alignment of
monetary periods with simulation steps, and independent cost evidence still
require their corresponding owners. A replay uses the candidate profile
recorded by the Trinity manifest so the applicable assumptions can be read
alongside the compiler and execution results.

## Persisted Frontier Artifacts

`PolicyFrontierReport` and `RejectedAlternativesSummary` support schema v1 and
v3. Ordinary new producers write v3; schema v2 was unissued and is rejected.
Bounded compatibility tests round-trip synthetic v1 golden payloads
byte-exactly through the version-specific projection. An authentic committed
historical v1 fixture corpus is `not_established`, and complete historical
1.0 snapshot replay remains UNRUN. The v3 report DTO validator compares the
supplied source set with projected eligible identities, checks for duplicates
within the source and unknown sets and overlap between those sets, and
requires the projection assessment status to be `denominator_limited` when
the supplied source set differs from projected eligible identities or the
supplied unknown set is nonempty. It does not authenticate or independently
reconcile unknown identities. The ordinary
`PolicyArtifactBuilder._build_frontier_report` path does not receive an
independent source or unknown-eligibility input: it copies the projection's
eligible identities into the source field and leaves
the unknown set empty. That validation is self-derived on the ordinary path;
it cannot detect candidates omitted before registry projection and does not
establish a complete upstream universe. A missing registry remains
`basis_limited` and unranked. The summary has its own v3 `view_projection`,
not the report-level source/unknown fields. These artifacts remain candidate
material and do not confer runtime authority. See the
[artifact migration and rollout guidance](../../../../ops/migrations/ir/README.md#scientist-frontier-artifact-v3).
## Completed Graph-Method Metric Observations

The Scientist runtime candidate can consume a completed, Runtime-owner-selected
graph-method execution as bounded metric observations. It rechecks the selected
SimulationResult, execution bundle, binding set, current sparse pre-dispatch
input snapshot, output, and compiled objective/unit contract through selected
Core artifact profiles. The registered Ex-Ante methods accept paired amounts
(`policy.evaluation.ex_ante_simulation@1.0.0`) or paired USD inputs
(`policy.evaluation.ex_ante_simulation_usd@1.0.0`). Each recomputes the mean of
scenario minus baseline from the captured current inputs under its own signature.
A positive change denotes a higher amount. An objective determines whether this
is desirable. Method units alone cannot establish the units of source columns. Direct HTE
method results, unverified or stale projections, legacy vector schemas, missing
owner selection, and incomplete bindings do not become graph observations by
label or shape alone.

An admitted observation is candidate evidence for the configured objective
scorer. It does not establish population representativeness, causal validity,
empirical calibration, legal meaning, permission, or publication authority.
Those predicates remain separate and must retain their own typed limitations.
The source proposal's selected producer/consumer tests and native lint receipt
do not replace the composed Runtime integration replay; that replay remains
required before this candidate is treated as verified.


For the completed method-metric follow-up, an omitted
`method_metric_source_run_id` remains the explicit absence that selects the
legacy route. Runtime emits projection identity, projection basis, required
flag, and request status as one capsule: the consumer checks their consistency
before scoring, and a missing status or partial/unknown family cannot become a
legacy request. Total erasure of all four protocol keys remains indistinguishable
from a historical empty context; a removal test records this bounded residual.
A present malformed selector remains invalid through the funnel
and cannot fall back to a default score. The concrete Runtime owner and protected
read surface are still required for the composed capability.

## Current policy diagnosis and candidate edits

`polisyos scientist compare-current-policy --request REQUEST.json --cas-root CAS --trust TRUST.json`
compares a pinned policy edition, independent population roster, delivery journal, and
measurement definition. The local operator appoints the legal catalog's signing key in
`TRUST.json`. Enactment, effective date, and availability at the knowledge cutoff are
checked independently. The result identifies queue stages, affected cases, denominator
coverage, and the roles responsible for reviewing each proposed change.

Pass the returned `comparison_ref` to
`polisyos scientist compare-current-policy --read REF.json --cas-root CAS --trust TRUST.json`
to recompute the report from its exact sources. Pass `--selected-rule-ref RULE.json` to
check its applicability to another selected view. An incomplete or incomparable journal
limits the affected estimates. Scenarios retain their candidate status and their explicit
process assumptions. Normative proposals require review by the competent legal owner.
