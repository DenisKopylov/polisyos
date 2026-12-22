# Tools (`tools/`)

## Purpose

`tools/` is the canonical executable surface of `policy-engine`: it provides the unified `polisyos-tools` CLI, a zoned implementation layout, and historical records of retired compatibility paths.

## Early source-execution evidence

`tools/authority` starts an isolated, no-site host and a fresh recorded child
for an existing target, for example `tools/authority tools ...`,
`tools/authority runtime ...`, `tools/authority server ...`, or
`tools/authority test ...`. The test route is serial and disables automatic
plugin loading. `tools/authority diagnose` reports the host profile and any
available confidence-ledger diagnostic.

The host selects Python sources from the committed Git tree and records an
initializer only when its source matches those selected bytes. A mismatch may
still run as candidate work, without producing qualifying execution evidence.
The host uses the checkout's existing `.venv`; tests and non-Python data are
outside this source selection.
Module subclasses can be retained when their class hierarchy and callable
surfaces are bound in selected initializer namespaces. The recorder reads their
module dictionaries without invoking subclass getters, and refuses unbound
classes or unsupported mutable class and callable state. This does not prove
which class-construction provider produced a class: a substituted empty class
with matching module metadata can remain structurally bound. The retained
diagnostic therefore does not establish class construction provenance, lazy
export resolution, or provider state through a protected operation.
In the selected environment, pytest's default assertion-rewriting finder changes
its session state and causes the capture to fail closed. A Protocol control with
`--assert=plain --noconftest` can collect evidence, but does not qualify the
default profile.
For installed Python providers encountered by normal imports, the host may
download the corresponding wheel named in the committed `uv.lock` into memory
and compare its locked digest, metadata, and source member with installed bytes.
Downloads are bounded; unavailable, ambiguous, modified, or unsupported inputs
remain unqualified and imports can continue as candidate work. This check does
not install or persist wheels, qualify native extensions, or establish a complete
dependency profile. Reentrant or concurrent imports during selection and mutable
installer or finder state remain unqualified. `diagnose` reports the selected and
refused module counts. The checkout's selected `.venv` may point to an existing
environment; a provider member reached through an additional symlink is refused.
The unified tools dispatcher offers the host another diagnostic handoff after
a preflight lookup or tool import has loaded the ledger. An unavailable or
unverified handoff leaves the command in the candidate band.
The shell supplies a minimal environment, so configurations needed by services
must be admitted separately. A recorder or diagnostic alone does not establish
N9 authority: provider, decision-state, currentness, and protected-use premises
remain the confidence ledger's responsibility. Direct console scripts and
module invocations remain candidate routes until they use the early host.
After the target returns and its output is flushed, the host closes the capture,
releases its live execution holds, and restores its own import hooks. A closed or
failed capture cannot support a later authority decision or be restarted in the
same process. An in-progress initializer prevents closing.

### Local archive read allowance

For an explicitly supplied wheel directory, the host reads at most 224 MiB
of compressed archives per process by default. When a larger local inventory
is needed, pass `--local-wheel-read-mib N` alongside `--wheel-dir`, before
the entry name. The range is 1 to 400 MiB. The N11 child receives the same
limit and accounts for its own reads. The diagnostic output reports both the
limit and the bytes charged. This is an I/O allowance only. The in-memory
archive cache remains capped at 224 MiB, the network profile at 128 MiB in
total, and the per-archive limits at 32 MiB for native extensions and 96 MiB
for local Python sources. An unavailable member still fails its own checks.

### Callable Foundry package check

To check the selected compile and execute packages, start a fresh process from
`policy-engine/` with the retained distribution archives for this interpreter.
Select each wheel by the installed name, version and wheel tags in `uv.lock`.
Use its original filename and verify its SHA-256, WHEEL and METADATA before use.
The host independently checks selected members. A missing archive remains an
unresolved provider input.

```bash
tools/authority --wheel-dir "${WHEELS:?select the local locked provider directory}" test \
  --assert=plain --noconftest -o addopts=--import-mode=importlib \
  tests/unit/runtime/quality/test_confidence_ledger_execution_optional_import.py::test_retained_callable_foundry_facade_maps
```

The test checks both complete export maps, resolves representative provider
routes, and rejects a missing recorder, a changed map and a replaced callable.
Check the test's terminal status. A failure after a successful map read can
come from importing a provider. The first recorded module refusal and
the recorder's terminal reason are separate observations. Neither the number of refused
modules nor the number of expected exceptions measures faulty exports.
For the package method replacement control, start a fresh process with the same
arguments and select `test_retained_callable_foundry_method_replacement` in the
same file. Results apply only to this selected plain-assertion profile.

## Where to Start

- CLI boundary: `pyproject.toml` (`[project.scripts] polisyos-tools = "tools.cli:main"`).
- Command router: `tools/cli.py`.
- Tool metadata, aliases, dependency graph, and documentation generation: `tools/registry.py`.
- Canonical implementation roots:
  `tools/devx/`, `tools/quality/`, `tools/ops_runners/`,
  `tools/research/`.
- Operational runner implementation lives in `tools/ops_runners/**`.
  Declarative operational contracts live in `ops/**`.

- Non-CLI design/a11y helper surface: `tools/design/`.

## Public Entrypoints

| Entrypoint                                   | Contract                                                                              |
| -------------------------------------------- | ------------------------------------------------------------------------------------- |
| `uv run polisyos-tools <category> <command>` | Primary human/CI entry point for all tools.                                           |
| `python -m tools.cli`                        | Low-level CLI boundary for debugging and embedding.                                   |
| `tools/design/*`                             | Node/TypeScript design and accessibility helpers invoked from the frontend workspace. |
| `docs/reference/tools.md`                    | Generated reference for the public command catalog.                                   |

## Depends On / Depended On By

- **Depends on:** `tools.lib/*`, zoned category packages, `pyproject.toml`,
  `uv`, and registry metadata in `tools/registry.py`.

- **Depended on by:** contributor workflows, local quality gates,
  `.github/workflows/*`, the generated tool reference, onboarding, and release/ops
  automation.

## Zones

| Zone       | Categories                                                                                                      | Purpose                                                                                    |
| ---------- | --------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| `devx`     | `workspace`, `architecture`, `connectors`, `foundry`                                                            | contributor setup, scaffolding, repo structure, codegen                                    |
| `quality`  | `lint`, `diagnostics`, `validation`, `testing`, `ci`                                                            | quality gates, diagnostics, validation, mutation/integration checks                        |
| `ops`      | `calibration`, `cloud`, `data`, `deploy`, `ops-experiments`, `migrations`, `release`, `runtime`, `ukraine_data` | CLI zone backed by `tools/ops_runners/**` for runtime/release/data/cloud operational flows |
| `research` | `benchmarks`, `demos`, `research-experiments`                                                                   | benchmark orchestration and manual research/demo surfaces                                  |

Canonical implementation layout:

```text
tools/devx/<category>/
tools/quality/<category>/
tools/ops_runners/<category>/ # executable operational runners
tools/research/<category>/
```

The physical `experiments/` directory appears under both `ops` and `research`.
The public CLI categories are intentionally `ops-experiments` and
`research-experiments` so the command catalog has no duplicate category names.

Historical compatibility-window note (not a current retirement receipt):

```text
tools/{architecture,connectors,foundry,migrations,demos}/...
```

The prior migration note recorded a planned sunset of 2026-09-01; see Current
State below for the inspected disposition and its owner-sign-off limit.

Additional non-CLI helper surface:

```text
tools/design/
```

## Common Commands

The commands below were smoke-tested on `2026-04-17` unless explicitly marked as `conceptual`.

| Command                                                       | Purpose                                                                | Status                              |
| ------------------------------------------------------------- | ---------------------------------------------------------------------- | ----------------------------------- |
| `uv run polisyos-tools --help`                                | Show the root CLI and global options.                                  | `smoke-tested`                      |
| `uv run polisyos-tools list --by-zone`                        | Browse the public command catalog by zone.                             | `smoke-tested`                      |
| `uv run polisyos-tools graph --format mermaid`                | Generate a Mermaid dependency graph for the tools.                     | `smoke-tested`                      |
| `uv run polisyos-tools docs --output docs/reference/tools.md` | Regenerate the tool reference.                                         | `smoke-tested`                      |
| `uv run polisyos-tools workspace ci-parity --skip-browser`    | Run the local CI-like pass, including documentation checks by default. | `conceptual` (heavy aggregate gate) |

## Test And Verification

| Command                                                                                                                                                          | What it verifies                                                        | Status         |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------- | -------------- |
| `uv run polisyos-tools validation check-docs-accuracy --repo-root .`                                                                                             | Documentation and generated references agree with the repository state. | `smoke-tested` |
| `uv run pytest -q tests/repo_quality/tools/test_unified_cli.py tests/repo_quality/tools/test_phase5_tooling.py tests/repo_quality/tools/test_tools_hardening.py` | CLI boundary, registry contract, hardening and compatibility behavior.  | `conceptual`   |

## Reference Docs

- [Validation README](./quality/validation/README.md)
- [Workspace DevX README](./devx/workspace/README.md)
- [Architecture DevX README](./devx/architecture/README.md)
- [Connectors DevX README](./devx/connectors/README.md)
- [Foundry DevX README](./devx/foundry/README.md)
- [Design Tools README](./design/README.md)
- [Ops Experiments README](./ops_runners/experiments/README.md)
- [Research Experiments README](./research/experiments/README.md)
- [Ops README](../ops/README.md)
- [Tool Reference](../docs/reference/tools.md)
- [CI/CD Platform How-To](../docs/how-to/operate-ci-cd-platform.md)

## Current State

- `tools.lib.fs.atomic_write_text` and `atomic_write_bytes` record their own
  temporary pathname and descriptor device/inode before write, flush or file-fsync.
  A pre-replace failure preserves the prior destination and attempts to remove only that temporary
  output. If the OS denies cleanup, the original exception remains primary and
  an exception note names the residual pathname and cleanup error.
  Cleanup checks the leaf without following links and retains a replaced file
  or symlink with an ownership-change note. This check does not claim protection
  against arbitrary concurrent pathname mutation after that observation.
  `atomic_write_json` renders before delegating to the same text writer.
  Successful bytes and the existing migration CLI formats are unchanged.
  Replace is the publication boundary: a failure reported after publication does
  not promise rollback or power-loss durability. The active `SecureOutputRoot`
  continues to use its existing descriptor-owned writer; its scoped writes do
  not acquire the unscoped atomic-replace or rollback contract.

- Native filesystem-confined probes keep ordinary output writes inside one fresh
  external scratch root. The macOS fence also allows data I/O to the kernel
  `/dev/null` discard sink, which native read-only Git requires. This allowance
  grants no file creation, rename or unlink outside scratch; checkout, outside
  files and symlink-mediated writes remain protected. Linux confinement is unchanged.

- `tools/registry.py` still emits generic generated wording that the legacy
  wrappers sunset on 2026-09-01. At the inspected tree,
  `tools/registry.py::LEGACY_ENTRYPOINTS` is empty, and
  `tests/repo_quality/tools/test_phase4_consolidation.py::test_phase1d_legacy_tool_paths_are_retired`
  asserts that the five paths listed above are absent; inspection found them
  absent. This supports a code-inspected retired disposition for those paths,
  not an owner sign-off or closeout receipt. That generic sentence needs owner
  reconciliation. New implementation belongs under the zoned paths.

- `tools/design/` intentionally stays a small manual/CI helper surface for
  Node-based brand and accessibility checks rather than part of the Python
  unified CLI registry.

- `tools.registry` is the source of truth for aliases, lifecycle status,
  dependency edges, and documentation generation.

- `workspace ci-parity` remains the primary local umbrella check for tool
  and documentation surfaces.

- Last updated: 2026-10-14

Measurement authors: follow the [input disclosure and register-reader contract](../docs/how-to/author-measurement-instruments.md) before adding an absence verdict.
