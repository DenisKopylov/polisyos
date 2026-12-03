# tools/research/benchmarks

The root `benchmarks/` package owns the harness, metrics, and suite registry.
Operational launchers live in `tools/research/benchmarks/`.

## Scripts

| Script | What It Checks | Current Status |
|---|---|---|
| `run_all.py` | canonical suite-registry benchmark launcher | canonical operational entry point |
| `jax/bench_domain.py` | Release-gate domains `bayesian`, `optimization`, and `survey` on representative current-API inputs | current; supports `--json` |
| `jax/bench_simulation.py` | Throughput of the current `agent_sim` executor (`PureExecutor` + `TaxationMechanism`) | current; supports `--json` |
| `lex/benchmark_lex_llm_steady_state.py` | steady-state Lex SPO LLM throughput probe | manual/research |
| `lex/benchmark_lex_llm_sweep.py` | sequential config sweep over the Lex steady-state benchmark | manual/research |
| `model_roles.py` | candidate quality and observed latency for five policy roles | manual/research |

## Role in the System

- canonical tools-facing launcher for the benchmark registry;
- supporting engineering JAX/Lex smoke probes;
- local source of baseline measurements for `tests/unit/foundry/benchmarks/*`.
- canonical `run-all.py` writes reports to `tools/research/benchmarks/_reports/` unless `BENCH_JSON_DIR` overrides it.

## Retained benchmark addresses

The checkout and source distribution retain these forwarding modules for
compatibility with callers outside the finite repository census.

| Retained address | Canonical owner | Supported behavior |
|---|---|---|
| `tools.research.benchmarks.harness` | `benchmarks.harness` | The same harness objects. |
| `tools.research.benchmarks.metrics` | `benchmarks.metrics` | The same metric objects. |
| `tools.research.benchmarks.suite_registry` | `benchmarks.suite_registry` | The same registry objects and CLI output and exit status. |

Repository jobs such as `run_all_benchmarks.sh`, `run_local_sota_profile.sh`,
and `run_parallel.py` use the canonical suite registry. Retire each forwarding
module after its remaining supported callers can use its canonical address.
The wheel ships `tools/`. The source distribution also ships the
`benchmarks/` package and provides the workspace for the repository benchmark
launchers and forwarding modules.

## Limitations

- Canonical suite execution uses `run_all.py`, `run_all_benchmarks.sh`, and `polisyos-tools benchmarks run-all` under `tools/research/benchmarks/`;
- JAX entry points call the shared `apply_jax_env_defaults()` before importing JAX;
  backend selection is still determined by the existing helper and the operator's environment.
- The root `benchmarks/` remains a backend library/reporting and compatibility layer, not a user-facing entry point;
- Measurements vary by CPU/GPU backend, so regression comparisons should keep the JSON output alongside the environment in which it was produced.

## Examples

```bash
uv run polisyos-tools benchmarks run-all --help
PYTHONPATH=src:. python3 tools/research/benchmarks/jax/bench_domain.py --repeat 3
PYTHONPATH=src:. python3 tools/research/benchmarks/jax/bench_domain.py --repeat 3 --json
PYTHONPATH=src:. python3 tools/research/benchmarks/jax/bench_simulation.py --agents 20000 --steps 24
```

## Policy model roles

The role benchmark evaluates a source grammar baseline and optional existing loopback models
using the Scientist gateway. Choose models already approved for local use. The same held-out
specimens are supplied to every profile, while manual annotations stay with the independent scorer.
Output includes case selection, input hashes, configured and observed model IDs, outcome counts,
provider-reported usage and cost where present, and nearest-rank p95 latency. Each repeat issues a
new completion. The two JSON wire formats can be compared with separate attempt receipts.

```bash
python -m tools.research.benchmarks.model_roles \
  --model qwen2.5-0.5b-instruct-q4_k_m=http://127.0.0.1:49206/v1 \
  --model qwen2.5-1.5b-instruct-q4_k_m=http://127.0.0.1:49208/v1 \
  --guided --max-live-attempts 42 --output guided.json
python -m tools.research.benchmarks.model_roles --rescore guided.json --output replay.json
```

Run from a source checkout for the bundled specimens, or supply `--cases` and `--rubric`
with the original input files. `--advise CASE_ID ROLE PROFILE` reads a guided benchmark
through `--rescore` and takes independently recorded digests via `--report-sha256` and
`--attempts-sha256`. It resolves the exact useful model outputs for the selected case and
role and emits candidate-only advice. A matching marker cannot substitute for missing outputs.

The corpus covers five roles with two public-policy specimens per role, English and Ukrainian,
and plain, sparse and conflicted conditions. The annotations encode surface and source checks for
the listed specimens. Broader model quality, paraphrase coverage, novel mechanism families and
independent model-family confirmation require separate samples. A successful candidate quality
score carries candidate-only authority. Model aliases and observed token usage need a serving
receipt to establish the loaded weight revision. Local hardware cost requires its own measurement.
