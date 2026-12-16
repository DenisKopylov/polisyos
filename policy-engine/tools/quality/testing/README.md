# Testing Tools

`tools/quality/testing` contains Phase 4 tooling for the local smoke path and test-suite economics.

### Bounded local command execution

`process_budget.py` is a coordinator-owned runner for one explicit local command. It starts a new
process session, captures combined output once in `command.log`, and writes compact resource
metadata to `result.json`. The requested output directory must not already exist; its parent and
the command working directory must be on the same filesystem. The runner refuses to start below
the configured disk floor, stops the command group when a sampled RSS, wall-time, or disk limit is
crossed, and reports the child's actual exit separately from `RESOURCE_ABORT`. RSS is a sampled
sum of the root process and psutil-observed descendants, so brief processes may be missed and a
child that changes its process group or session is outside the cleanup boundary. Safe group cleanup
requires `waitid(WNOWAIT)`; the runner refuses admission if the platform lacks it and keeps the
unreaped session leader until cleanup signals finish. It enumerates live group members by process
and session identity, requiring consecutive empty observations before declaring the group quiescent;
this records only observed quiescence in the original group, not a guarantee that all descendants
stopped. If psutil reports that the root disappeared during RSS sampling, the runner briefly waits
for `waitid(WNOWAIT)` to confirm that exact child exit; any unconfirmed disappearance or other RSS
measurement failure remains a resource abort. Inaccessible membership scans remain unresolved.
The tool does not install dependencies, select workloads, record environment values, or establish
product evidence.

For supervised pytest commands, an unset or empty `PYTEST_DEBUG_TEMPROOT` is set in the child
environment to a private directory below that command's unique output directory. This prevents
later pytest sessions from rotating away an earlier command's retained `tmp_path` fixtures. A
non-empty caller-selected `PYTEST_DEBUG_TEMPROOT` is preserved, and an explicit pytest
`--basetemp` continues to select the session's exact base directory. All other environment values,
pytest arguments, assertion settings and `PYTEST_ADDOPTS` pass through unchanged. A host launcher
that clears environment values may still require the caller to pass an explicit `--basetemp`.

Use direct pytest for ordinary in-process unit tests. Tests whose results depend on admitted
source/provenance checks or an early host-admission profile must retain `./tools/authority`.

```bash
python tools/quality/testing/process_budget.py \
  --output-dir _build/.tmp/e02/n6-r24 \
  --cwd . \
  --max-rss-bytes 4294967296 \
  --wall-seconds 2700 \
  --disk-floor-bytes 3382286745 \
  --sample-interval-seconds 0.5 \
  -- .venv/bin/python -B -m pytest <source-qualified-test-arguments>
```

### Explicit live initial-N5 witness profile

For the served A → B → B → B → C scenario, pass `--require-live-initial-n5`
inside the authority launcher's `test` arguments. The launcher intentionally
clears outer environment variables. Pytest activates the existing stronger
initial-A observer inside the admitted process and restores its test-only
setting afterwards. The selected test refuses a missing retained host before
starting its numerical scenario; collection alone is not an execution PASS.

```bash
tools/authority --wheel-dir <admitted-wheel-directory> test \
  --require-live-initial-n5 \
  tests/integration/core_runtime/test_candidate_experiment_generations_served.py::test_genuine_candidate_experiment_generations_retain_then_advance_frontier
```

## Commands

Working directory: `policy-engine/`.

### DFK native-byte witness

For the bounded I2 Linux invalid-byte Git-path witness, follow [`dfk_byte_witness/README.md`](dfk_byte_witness/README.md). It reuses the existing DFK census and tracked source-admission/C134 capture helpers; it does not close LA-006 or establish whole I2.

### Local integration stack

```bash
uv run python tools/quality/testing/local_integration_stack.py up
uv run python tools/quality/testing/local_integration_stack.py smoke
```

What it does:

- starts a fixture-backed Runtime API on `127.0.0.1:8000`;
- starts the dashboard development server on `127.0.0.1:5173`;
- checks `/health`, the dashboard root page, and proxy health at `/api/v1/health`;
- in `smoke` mode, runs `corepack pnpm run test:e2e:smoke` and then shuts down the stack cleanly.

### Reusing local diagnostic attempts

Keep the selected revision, tree, lock, measured environment, declared inputs,
profile and job together in `DiagnosticScope`. Run each attempt in its own
scratch directory. Before scratch expires, use `replay_attempt` and
`record_from_observation` to obtain a detailed projection. Bind the JUnit
digest from the replay's source evidence separately, along with the phase and
collection digests. A refused preflight has no execution reports.

Retain `receipt_digest` with the scope and owner in an independently admitted
manifest. Compare later deliveries with these pins using
`verify_diagnostic_receipts`. Rebuilding pins from the incoming batch defeats
the comparison. The verifier reports missing or changed attempt IDs for
selective replay. Run each replacement under a fresh ID and keep the earlier
attempt accessible. A real failure stays visible in its owner's results.

`complete` describes receipt coverage. A complete batch can contain a timeout,
a failure, a conflicting message or an unrun attempt. It grants no release
authority. Compact CI projections cover collection, ordinary pass or call
failure totals, and missing selectors. Supply detailed records for other
outcomes. Only detailed records contribute to unique node counts. Compact
occurrences include repeats and cannot establish the total number of tests.

### Test economics report

```bash
uv run python tools/quality/testing/report_test_economics.py \
  --report quality=_build/.tmp/test-reports/quality-and-unit.xml \
  --report runtime-http=_build/.tmp/test-reports/runtime-http.xml \
  --report integration=_build/.tmp/test-reports/integration.xml \
  --allow-missing \
  --output _build/.tmp/test-reports/test-economics-summary.md
```

What it renders:

- totals by suite lane;
- top slowest tests;
- active and expired quarantines from `tests/quarantine.toml`.

## Local production-data status

The local production-debug probe supports `--require-passing`. Its
`production-data-static` check preserves every missing scenario source family
reported by the source-family binding path and emits
`production_data_scenario_contracts_missing` as a warning issue. A separate
construct failure can still make the overall check fail. A construct blocker or
construct-to-capability resolver result remains visible as separate evidence
and does not stand in for a missing source family. W12.A invokes the probe with
`--require-passing` and consumes the child report status as well as its exit
code. These local compatibility findings do not establish source authority or
close the capability-graph replay requirements.

### Playwright quarantine guardrail

```bash
uv run python tools/quality/testing/check_playwright_quarantines.py
```

What it validates:

- each `@flaky` / `@quarantine` Playwright test has an entry in `tests/quarantine.toml`;
- the selector for `runner = "playwright"` matches the test's full tagged title;
- the registry contains no stale Playwright selectors that match nothing.

### E11 review freeze and batch gate

`review_freeze.py` is E11's lane-local, committed freeze/disposition bridge. It owns the minimum
append-only scheduling record that the existing `build_review_package.py` does not own, then hands
the packager raw checklist bytes unchanged. It is deliberately a direct script: this is
`implemented_but_not_orchestrated`, not a new unified-tool registry or a claim that replay producers
are automatically wired to require it.

From the repository worktree root, declare one lane's required independent-review roster and append
a candidate freeze. The marker is not a frozen boundary until the exact ledger bytes are committed.
The ledger must live at `.e11/<lane>.ledger`; opaque results, findings, checklists, and packages
must live below ignored `tmp/e11/` and remain byte-for-byte available while the ledger is consumed.
Use one ledger per lane wave; a later independent wave opens a new ledger rather than rewriting or
reopening a closed transcript.

```bash
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  open --lane gy-def6 --receipt-chain layer3-gy-confidence-chain \
  --review-base <prior-reviewed-commit> \
  --required-review architecture --required-review quality \
  --at 2026-08-08T12:00:00Z
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  freeze --lane gy-def6 --receipt-chain layer3-gy-confidence-chain \
  --at 2026-08-08T12:01:00Z
git add .e11/gy-def6.ledger
git commit -m "chore: freeze GY-DEF6 review source"
```

`--review-base` is frozen with the opening roster: it must be an ancestor of, and different from,
the frozen source commit. Full packages are accepted only from that exact base to the frozen source;
successor delta packages are accepted only from their superseded freeze's source to the repaired
source. An empty canonical package therefore cannot be used as a review receipt.

The freeze recomputes an implementation-source identity over all tracked `policy-engine/` paths
except `policy-engine/docs/`, `policy-engine/architecture/`, and the exact ledger file. There is no
caller-supplied receipt exclusion: that would let a declaration hide source movement. The ledger's
transient lock is also excluded so the gate can atomically append its own marker. The gate also
fails closed when a source path is marked assume-unchanged or skip-worktree, or when local Git stat
cache settings weaken freshness checks. E11 does **not** use E12's authority import closure—E12
binds an artifact's identity, whereas this boundary binds reviewed implementation source. This
choice intentionally does not cover ignored/untracked ambient inputs, runtime environment,
documentation, governed-artifact semantics, reviewer independence, or receipt-chain semantics.

Build a full package for the frozen source with the existing packager, commit the byte binding, and
record one opaque result for every named reviewer. The gate recomputes the package bytes with the
canonical packager and re-binds package/result bytes at every consuming operation. Roster membership
and presence are recomputed; actual reviewer identity, independence, and real-world completeness
remain institutionally supplied. Missing required results fail closed.

```bash
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  build-full --lane gy-def6 --freeze-id <freeze-id> \
  --base <review-base> --head <frozen-source-commit> \
  --output tmp/e11/gy-def6.full.review
git add .e11/gy-def6.ledger && git commit -m "chore: bind GY-DEF6 full review package"

# The reviewer writes opaque bytes below ignored tmp/e11/.
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  record-review-result --lane gy-def6 --freeze-id <freeze-id> \
  --package-id <package-id> --reviewer architecture \
  --result tmp/e11/architecture.result --at 2026-08-08T12:10:00Z
git add .e11/gy-def6.ledger && git commit -m "chore: bind architecture review result"
```

Disposition consumes a result ID, so a finding is traceable to a package bound to the frozen source.
Normal human classifications are always conservative while frozen:

```bash
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  disposition --lane gy-def6 --finding-id DEF6-001 --finding tmp/e11/DEF6-001.review \
  --declared-class blocking --classification-provenance institutionally_supplied \
  --review-result-id <architecture-result-id> --at 2026-08-08T12:11:00Z
```

The v1 debt path is deliberately narrow: only a re-run, byte-bound Ruff `I001` import-order
diagnostic is `recomputed` and may become `debt`. Docstring, naming, style synonyms, missing
evidence, and institutional classifications conservatively become `batch`; a false `cosmetic`
declaration cannot produce debt. The ledger re-runs that I001 predicate when it is read, so a
self-hashed hand-authored `debt` event is rejected too. This sole permissive path intentionally
does not consume a caller-supplied review base or roster: it is a source-local scheduling debt,
not proof that the independent reviews are complete, and it cannot advance `replay`.

```bash
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  derive-ruff-i001 --source-path <policy-engine-source-with-I001> --output tmp/e11/I001.review
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  admit-ruff-i001 --lane gy-def6 --finding tmp/e11/I001.review \
  --at 2026-08-08T12:11:00Z
```

An open batch blocks `replay`. After one or more accepted repairs, commit the source, append and
commit a superseding freeze, then pass every carried unresolved member to the existing delta
packager. Build the delta **before** resolving its members; the delta package preserves the exact
raw finding bytes as `--prior-findings`.

```bash
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  freeze --lane gy-def6 --receipt-chain layer3-gy-confidence-chain \
  --supersedes-freeze-id <old-freeze-id> --at 2026-08-08T12:20:00Z
git add .e11/gy-def6.ledger && git commit -m "chore: freeze repaired GY-DEF6 source"
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  build-delta --lane gy-def6 --freeze-id <successor-freeze-id> \
  --checklist-output tmp/e11/gy-def6-batch.checklist \
  --base <old-frozen-source-commit> --head <repair-commit> \
  --output tmp/e11/gy-def6-delta.review
git add .e11/gy-def6.ledger && git commit -m "chore: bind GY-DEF6 delta review package"
```

After every required reviewer records a result for the successor delta, resolve each carried member
with a structural witness. Build the delta before resolving members; a free-form “done” string is
refused.

```json
{"accepted":true,"finding_id":"DEF6-001","repair_freeze_id":"<successor-freeze-id>","review_result_sha256":"sha256:<delta-result-digest>","schema_version":"policyos.review_freeze.resolution.v1"}
```

```bash
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  resolve --lane gy-def6 --finding-id DEF6-001 \
  --review-result-id <delta-result-id> --resolution tmp/e11/DEF6-001.resolution.json \
  --at 2026-08-08T12:30:00Z
git add .e11/gy-def6.ledger && git commit -m "chore: bind GY-DEF6 batch resolution"

# The receipt must already be a committed governed artifact owned by the chain workflow.
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  replay --lane gy-def6 --freeze-id <successor-freeze-id> \
  --receipt policy-engine/architecture/policy_design_case/<replay-receipt>.json --at 2026-08-08T12:31:00Z
git add .e11/gy-def6.ledger && git commit -m "chore: record GY-DEF6 replay receipt"
python3 policy-engine/tools/quality/testing/review_freeze.py \
  --ledger .e11/gy-def6.ledger \
  close --lane gy-def6 --freeze-id <successor-freeze-id> --at 2026-08-08T12:32:00Z
git add .e11/gy-def6.ledger && git commit -m "chore: close GY-DEF6 scheduling ledger"
```

`replayed` and `closed` are explicitly **E11 scheduling-ledger states only**. They carry
`state_scope=e11_scheduling_ledger_only`, `state_claim_grade=degraded_institutional_scheduling_record`,
and `state_semantic_validity=not_established`: the tool content-binds an already committed receipt
but cannot establish its chain membership, semantic validity, reviewer independence, or repair
acceptance. The ledger, checklist, and generated I001 evidence carry `research_only: true`,
`authoritative_for`, and `may_not_use_for` boundaries. The unchanged canonical review package and
opaque external inputs retain their own formats; this bridge does not relabel them or authorize
implementation, appoint an owner, validate receipt semantics, or amend a plan.

### Mutation testing

The Core Runtime subset stages the four checked-in curated catalog YAML defaults
listed by its target. Only those data files enter the temporary stage; private
or ignored data siblings and `production_data` do not. The staged catalog directory
is then included in pinned mutmut's `also_copy`, so its clean baseline sees the same
source-checkout defaults. Missing or outside-root static inputs remain harness
errors, not killed mutants or authorization failures. Mutation score and test/source
selections are unchanged. Native Darwin arm64 mutation execution remains unsupported.

```bash
uv run python tools/quality/testing/mutation.py --suite foundry --target backends
uv run python tools/quality/testing/mutation.py --suite scientist --target governance
uv run python tools/quality/testing/mutation.py --suite scientist --target all
uv run python tools/quality/testing/mutation.py --suite foundry --target results
```

What it does:

- exposes the canonical mutation-testing surface through `polisyos-tools`;
- runs `mutmut` against reviewed Foundry/Scientist target maps;
- calculates the kill rate and validates the threshold in one place.

## Sharding guidance

The test runners already support native sharding:

- `pytest`: shard by top-level directory and historical duration;
- `vitest`: `vitest --shard=<index>/<count>`;
- `playwright`: `playwright test --shard=<index>/<count>`.

The policy and recommended boundaries are described in [`tests/TESTING_POLICY.md`](../../../tests/TESTING_POLICY.md).

### TC SQL/MC portable witness

The internal [TC SQL/MC witness recipe](tc_sql_mc_witness/README.md) uses tracked
source-admission, bounded observer and subprocess harness files for an explicitly
commissioned synthetic pytest run. It adds no automatic CI or public CLI dispatch.
