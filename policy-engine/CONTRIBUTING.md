# Contributing to PolicyOS Policy Engine

## Development Environment

The supported contributor baseline is Python 3.14.x, Node 22.x, with `uv 0.9.21` as the canonical
Python environment manager. `.python-version`, `pyproject.toml`, CI, and contributor docs are
expected to stay aligned to that single baseline.

In an existing checkout, share one `.venv` and the installed frontend modules.
Use `UV_NO_SYNC=1` during verification. Only the coordinator changes dependencies
or the index. Give a mutable database, cache, port or generator one writer at
a time. Independent tasks can run with separate outputs. Check the actual
[assignment and environment](tools/devx/workspace/README.md#main-checkout-assignments)
before writing. A missing profile is a setup failure.

Run the repository-local commands below from `policy-engine/`.

```bash
uv run polisyos-tools workspace bootstrap
uv run polisyos-tools workspace doctor
uv run polisyos-tools workspace verify
uv run polisyos-tools workspace ci-parity --skip-browser
```

If you need the manual path instead of the repo-local scripts:

```bash
uv sync --frozen --extra lint --extra test --extra runtime
uv run pre-commit install
corepack pnpm install --frozen-lockfile --ignore-scripts
cd apps/runtime-dashboard && corepack pnpm run playwright:install
```

Optional dependency groups in `pyproject.toml`:

- `lint`: mypy, pre-commit, ruff, and typeshed glue for contributor checks.
- `docs`: MkDocs Material and `mkdocstrings[python]`.
- `test`: pytest, pytest-asyncio, pytest-benchmark, hypothesis, and runtime HTTP test deps.
- `runtime`: the backend contributor umbrella (`runtime-http`, observability, structured logging).
- `research`: the full causal/research umbrella used for heavyweight Foundry/Scientist work.
- `all`: curated capability umbrella for broad product features; it is not the contributor meta-install.

Tiered bootstrap profiles map to the same surfaces:

- `minimal`: `lint + test`
- `docs`: `lint + docs`
- `runtime`: `lint + test + runtime`
- `research`: `lint + test + runtime + research`

System notes:

- JAX CPU works out of the box in the default dev setup.
- Apple Silicon environments may opt into `policy-engine[apple-metal]`; if the Metal backend
  becomes unstable, set `JAX_PLATFORMS=cpu`.

- GPU and accelerator dependencies stay opt-in; if you change them, document the expected local and
  CI environment in the PR.

- `uv run polisyos-tools workspace doctor --list-surfaces` prints the optional
  environment surfaces that the workstation doctor can validate.

## Code Style

- Ruff's product-root entry point is generated `ruff.toml`, which extends `ruff.generated.toml`;
  edit the fragments declared in `architecture/tooling/tool_config_split.toml`. From
  `policy-engine/`, Ruff auto-discovers this product config. A caller from the Git root must
  use `policy-engine/architecture/tooling/ruff/workspace_root.toml` so source roots and
  path-based settings resolve under the product directory. Ruff discovers `pyproject.toml`,
  `ruff.toml`, and `.ruff.toml`, with the nearest config winning and .ruff.toml taking
  precedence over ruff.toml and then pyproject.toml. The workspace generator projects
  per-file-ignore maps from direct product-root extenders only when the selected config path has
  literal path components and each positive relative matcher uses literal segments, `*`, or
  complete-component `**`. Path glob metacharacters, backslashes, negative or otherwise
  unrepresentable matchers, malformed maps, indirect/local maps, and overlapping child overrides
  fail closed; other nested Ruff settings remain local and outside workspace-root projection.
  The product-root pyproject.toml only declares Ruff as a lint dependency. Root automatic
  discovery excludes historical evidence snapshots and the separate Phase 8 roots; workspace
  commands pass maintained source and evidence-script roots explicitly. A bare `ruff check .`
  result is not the complete authored-Python denominator.
- The shared policy uses `line-length = 100`, `target-version = "py314"`, and rule prefixes
  `E`, `F`, `I`, `B`, `T20`, `N`, `UP`, `S`, `PT`, `SIM`, `RUF`, `ANN`, `C4`, and `TCH`;
  package-specific per-file ignores come from the split fragments.

- Public APIs must be fully type-annotated.
- Public Pydantic DTOs and contracts should use `ConfigDict(extra="forbid")`; in IR this is often
  inherited through shared base models such as `KernelModel`.

- Heavy or boundary-sensitive modules should be imported lazily via `if TYPE_CHECKING`,
  function-local imports, or package-level `__getattr__` facades. See `src/polisyos/fabric/__init__.py`,
  `src/polisyos/runtime/__init__.py`, and `src/polisyos/scientist/api.py` for the prevailing pattern.

- Use Google-style docstrings. The documentation conventions live in `docs/style-guide.md`.

## Testing

- Keep `tests/` structurally aligned with `src/`: `tests/<layer>/...` should mirror
  `src/polisyos/<layer>/...`.

- Test files follow `test_<module>.py`.
- Test functions follow `test_<scenario>()`.

Common fixtures and helpers:

- `runtime_api_env` and `build_runtime_api_env()` for FastAPI/runtime integration coverage.
- `store`, `cas_root`, and artifact helpers from `tests/_helpers/artifacts.py` for CAS-oriented
  tests.

- `in_memory_exporter`, `test_tracer`, and `test_tracer_provider` for observability assertions.
- `build_c7_synthetic_fixture()` and `persist_c7_synthetic_snapshot()` for synthetic observation /
  calibration flows used in integration and advanced Scientist tests.

Markers and decorators in active use:

- Registered markers in `pyproject.toml`: `integration`, `benchmark`, `property`.
- Common decorators in the suite: `pytest.mark.asyncio`, `pytest.mark.hypothesis`.
- `slow` is not currently registered as a standard repo-wide marker, so prefer the declared markers
  above unless you are introducing and wiring a new convention deliberately.

## Architecture Governance

- Freeze policy: `docs/explanation/freeze-policy.md`
- Import gate source of truth: `architecture/imports/policy.toml`
- Public surface source of truth: `architecture/public_surface/contract.toml`
- Public surface inventory: `architecture/public_surface/inventory.json` and `docs/reference/public-surface.md`
- Generated artifact lifecycle source of truth: `architecture/generated_artifacts.toml`
- Generated artifact reference map: `docs/reference/generated-artifacts.md`
- Workflow/toolchain baseline guardrail: `../.github/workflows/abi.yml`
- CI/CD operating model: `docs/how-to/operate-ci-cd-platform.md`
- Fast PR enforcement: `../.github/workflows/abi.yml`
- Standard PR enforcement: `../.github/workflows/ci.yml`
- Nightly platform assurance: `../.github/workflows/frontend-nightly.yml`
- Release policy workflow: `../.github/workflows/release.yml`
- Temporary exceptions registry: `architecture/imports/exceptions.toml` with human-readable sync in
  `architecture/imports/exceptions.md`

- Deep-import creep baseline: `architecture/baselines/imports/deep_import.json`
- Architecture guardrail temporary exceptions: `architecture/exceptions/guardrails.toml` with human-readable sync in
  `architecture/guardrail_exceptions_registry.md`

- Golden-path scaffolds: `polisyos-tools architecture scaffold`

Core import expectations:

| Module      | May import                                                                                         | Must not import                                        |
| ----------- | -------------------------------------------------------------------------------------------------- | ------------------------------------------------------ |
| `common`    | `common`                                                                                           | other `polisyos.*` packages                            |
| `ir`        | `ir`, `datasets`, allowlisted externals                                                            | `foundry`, `scientist`, `fabric`, `lex`, `runtime`     |
| `core`      | `core`, `ir`, `common`                                                                             | upper product layers on runtime paths                  |
| `fabric`    | `fabric`, `core`, `ir`, `common`                                                                   | `scientist`, `foundry`                                 |
| `foundry`   | `foundry`, `academic`, `core`, `ir`, `common`                                                      | `scientist`, `runtime`, `lex`, `fabric`                |
| `scientist` | `scientist`, `lex`, `foundry`, `fabric`, `runtime`, `core`, `ir`, `common`, `academic`, `datasets` | private or deep imports without an approved exception  |
| `runtime`   | `runtime`, `scientist`, `lex`, `foundry`, `fabric`, `core`, `ir`, `common`                         | unrelated research or batch layers                     |
| `lex`       | `lex`, `batch_common`, `fabric`, `ir`, `core`, `common`                                            | `scientist` / `foundry` without a registered exception |

CI responsibilities:

- `abi.yml` is the Fast PR lane: workflow governance, dependency review, import/docs/schema drift,
  fast unit checks, and ABI drift.

- `ci.yml` is the Standard PR lane: runtime HTTP, frontend quality/a11y, contract drift,
  smoke tests, and integration.

- `frontend-nightly.yml` is the Nightly lane: benchmark contours, bundle/lighthouse visibility,
  scheduled dependency audits, and OpenSSF Scorecard.

- `release.yml` is the Release lane: reproducible artifacts, release notes, SBOM/vulnerability
  policy, canary, attestations, and publish.

## PR Process

- Use branch names that match the change type: `feature/...`, `fix/...`, `docs/...`.
- Commit messages may be Russian or English, but they should describe the change clearly.
- Use the repository PR template in `../.github/PULL_REQUEST_TEMPLATE.md`.
- Apply the label taxonomy from `../.github/labels.yml`: at least one `kind:*`, exactly one
  `compat:*`, and exactly one `release:*`.

- If a documented package entrypoint changes, record whether the touched surface is
  `public_stable`, `public_experimental`, or `internal`.

- Required checks and merge expectations live in `docs/reference/quality-gates.md` and
  `docs/reference/merge-governance.md`.

- New subsystems and major surfaces must satisfy `docs/reference/ratchet-policy.md` and the
  Phase 7 ratchet section in the PR template.

- The default branch-protection bar is green `Fast PR / Gate` and `Standard PR / Gate`.
- Ask subsystem owners for review when a PR crosses package boundaries or changes contracts.
- Merge only after CI is green and all blocking review comments are resolved.
- Cross-boundary rollout PRs must include a `Migration owner`, rollout checklist, and release
  fragment.

## Release and Compatibility

- Version namespaces and deprecation rules live in `docs/how-to/release-policy.md`.
- If a release fragment is required for a public-surface change, include
  `surface_classification` alongside compatibility/migration notes.

- Treat architecture milestones (`Phase`, `WS`, ADR sequence) as planning vocabulary, not as
  package, schema, or runtime API versions.

- Supported release branches and security-reporting expectations are in
  `SECURITY.md` and `SUPPORT.md` in this product root.

## Documentation Requirements

- Write new or updated repository documentation in English. Localized copies are optional,
  informational derivatives governed by `docs/reference/documentation-language.md`.
- Every public class, function, and module needs a Google-style docstring.
- A new module under `src/polisyos/**` should update the nearest parent `README.md`.
- Major subsystem READMEs must keep `Where to Start` current when the recommended entrypoints move.
- Public facade changes should regenerate `docs/reference/public-surface.md`.
- Generated artifact lifecycle changes should update `architecture/generated_artifacts.toml` and regenerate
  `docs/reference/generated-artifacts.md`.

- A new IR type should be exported via `src/polisyos/ir/__init__.py` and verified against the ABI
  snapshot flow.

- A new connector should follow `docs/connectors/CONTRIBUTING.md`.
- Operator-visible, compatibility-sensitive, or rollout-sensitive changes should add or update a
  fragment under `release-fragments/unreleased/`.

- Release prep must freeze those entries into `_build/release-fragments/<version>/` before the
  tag is cut.

## Links

- `docs/connectors/CONTRIBUTING.md`
- `docs/style-guide.md`
- `docs/explanation/freeze-policy.md`
- `docs/reference/quality-gates.md`
- `docs/reference/merge-governance.md`
- `docs/reference/ratchet-policy.md`
- `docs/how-to/operate-ci-cd-platform.md`
- `docs/reference/operations/platform-acceptance-audit.md`
- `docs/how-to/review-rollouts.md`
- `docs/how-to/release-policy.md`
