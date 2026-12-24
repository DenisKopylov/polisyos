# Provider And Model Quality Drift Ledger

Owner: `@runtime-owners`
Source of truth: `tools/ops_runners/runtime/provider_quality_ledger.py`, `tools/ops_runners/runtime/canary_evidence.py`, and `tests/repo_quality/tools/test_provider_quality_ledger.py`
Source pin: `bafca83bff9ff49eef1466bc491a8420b5cd1dbb`
Validation status: Source and test-reference inspection only for this documentation update; the ledger runner and tests were not run.

PolicyOS records provider/model quality drift in
`policyos.provider_model_quality_ledger.v1` ledgers. The runtime quality bundle
ref is `provider_model_quality_ledger_ref`.

The ledger is built from deterministic simulated lanes and optional quarantined live
lanes. CI can populate the simulated lane metrics without network calls;
live-provider evidence can be attached later when a quarantined provider run is
available.

Each ledger entry is keyed by provider, model id, and model fingerprint. It does
not use raw credentials as keys and retained evidence samples are sanitized.
Hidden scenario answers and sentinel strings must not be written to public
exports, dashboard fixtures, or reusable memory.

Tracked metrics:

- schema failure rate and schema healing count
- JSON validity and tool-call validity
- grounding failure rate and citation faithfulness failure rate
- model disagreement rate
- latency, cost, and context pressure
- provider error rate
- selected-variant quality

Default production model choices must have recent evidence. Drift outcomes are:

- `approve`: the default model has fresh evidence within thresholds
- `require_review`: quality is usable but drift or pressure needs human review
- `demote`: the provider/model has crossed demotion thresholds
- `block_production_approval`: evidence is missing or stale for a production
  default

Build a ledger from canary evidence bundles:

```bash
uv run python -m tools.ops_runners.runtime.provider_quality_ledger \
  --input-root .polisyos/canary_evidence \
  --output .polisyos/provider_quality/provider_model_quality_ledger.json \
  --default-production-model simulated:policyos-sim-v1:fixture-fp:policy_drafting
```

The output contains `provider_model_quality_ledger_ref`, a deterministic
`sha256:` fingerprint over the sanitized ledger payload.

Controlled evidence-bound comparison:

```bash
uv run python -m tools.ops_runners.runtime.provider_quality_ledger \
  --input-root .polisyos/canary_evidence \
  --output .polisyos/provider_quality/provider_model_quality_ledger.json \
  --controlled-grounding-comparison-output .polisyos/provider_quality/controlled_grounding_comparison.json \
  --candidate-model gonka_proxy:Qwen/Qwen3-235B-A22B-Instruct-2507-FP8:Qwen/Qwen3-235B-A22B-Instruct-2507-FP8 \
  --candidate-model gonka_proxy:moonshotai/Kimi-K2.6:moonshotai/Kimi-K2.6 \
  --default-controlled-model gonka_proxy:Qwen/Qwen3-235B-A22B-Instruct-2507-FP8:Qwen/Qwen3-235B-A22B-Instruct-2507-FP8:policy_drafting
```

The controlled comparison uses one frozen data ref, norm ref, method ref, and
claim ref. Every candidate must meet the configured sample minimum (three by
default) before the comparison can support a default model. The reader checks
the saved task, request and observed references. Repeated identities and
contradictory successes remain visible as disputed observations and do not
increase the sample count. A recorded failed attempt still counts as a failure.

A v1 ledger aggregates across packs for each model. For a single-pack ranking,
filter the observations by pack before building the ledger. The comparison
reader rejects mixed aggregates because their per-pack means are unavailable.
Blinded profile selection checks each round in the supplied schedule, including
entirely missing branches. A round removed from both the assignment list and
the observations cannot be detected without an independent copy of the
schedule. Recorded costs describe completed rounds only. Agreement with the
supplied task is diagnostic and grants no permission to dispatch a request.

Simulated-lane results and quarantined live-provider results remain distinct.
A deterministic ledger build does not establish live-provider performance or
production deployment quality; model promotion still requires the governed
evidence basis and review described by the owner.
