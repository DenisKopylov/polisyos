# PolicyOS Policy Engine

[![CI](https://github.com/DenisKopylov/polisyos/actions/workflows/ci.yml/badge.svg)](https://github.com/DenisKopylov/polisyos/actions/workflows/ci.yml)
![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)
![License](https://img.shields.io/badge/license-proprietary-lightgrey.svg)

PolicyOS builds a causal operating system for policy and the custody of policy
justification. Recommendations and effects remain candidates until grounded
and validated within their declared scope.

See [what the system can substantiate](docs/explanation/policy-design-evidence-boundaries.md)
and the [work plan and research](../materials/README.md).
The [license](LICENSE) permits reading and static study. The commands
below assume separate authorization to run the software.

> Canonical product root: this directory. Phase 2A consolidates product tooling,
> local state, caches, and topology scopes under this root.

Owner: `@docs-owners`  
Source of truth: `docs/reference/contributor-start-here.md`, `docs/reference/public-surface.md`, `docs/reference/generated-artifacts.md`, and the command registry behind `polisyos-tools`  
Original documentation review: 2026-10-14

Source snapshot: `bafca83bff9ff49eef1466bc491a8420b5cd1dbb`.
This is an earlier documentation snapshot. The current checkout contains
changes to product source and tooling since that revision. The setup commands
and Foundry entry points below were checked against the current tree, but the
rest of this page has not been re-certified at the current revision. Component
presence, schema compatibility and a local smoke result do not establish a
completed policy-analysis or publication chain. Final E02 closeout remains
active, with Gate B, the commissioned 300k profile and G under separate
acceptance. See the [E02 work plan](../E02-WORK-PLAN.md) for current status.
See the [local documentation map](docs/README.md) and
[E02 snapshot](docs/reference/e02-documentation-snapshot.md) for current paths,
missing bridges and verification limits.

## Motivation

Policy evaluation rarely fits into a single simulator: it needs causal inference, heterogeneous data
integration, and governance checks before a recommendation is safe to ship. PolicyOS Policy Engine
addresses that by treating policy design, modeling, data acquisition, and runtime control as one
reproducible design. Its IR layer carries typed boundaries between those
concerns; the inspected implementation maps distinguish existing producers
and consumers from missing orchestration and verification.

## Component scope

- **IR**: lazy public facade, ABI-oriented contracts, and committed schema snapshots used as
  compatibility checkpoints.

- **Foundry**: JAX-oriented `compile() -> execute()` pipeline, measurement-aware calibration, and
  agent-simulation support for policy experiments.

- **Scientist**: workflow orchestration, governance pass registry, policy search, and
  causal/transportability surfaces.

- **Lex**: policy-facing NormPack and intervention assembly, consuming the
  Data Forge legal corpus and versioning artifacts.

- **Fabric**: source-declared connector families, built-in source profiles, `SourceExecutionPolicy`
  normalization, and async-ingestion-aware data-plane paths.

- **Observation**: observation contracts, causal-readiness bundles, and measurement-trust tiers
  used by calibration and governance flows.

- **Runtime**: FastAPI runtime surface, control-plane services, and a React dashboard for
  operators.

## Architecture Diagram

Arrows show responsibilities and dependency directions. They do not certify
a joined end-to-end runtime or a complete capability chain.

```mermaid
graph LR
  IR["IR<br/>Contracts"] --> Foundry["Foundry<br/>JAX compute"]
  IR --> Scientist["Scientist<br/>orchestration"]
  Fabric["Fabric<br/>Connectors"] --> Foundry
  Fabric --> Lex["Lex<br/>legal corpus"]
  Foundry --> Scientist
  Scientist --> Runtime["Runtime<br/>HTTP API"]
  IR --> Observation["Observation<br/>contracts"]
  Observation --> Foundry
```

## Quickstart for authorized contributors

```bash
git clone --branch codex/policyos-unified https://github.com/DenisKopylov/polisyos.git
cd polisyos/policy-engine
uv run polisyos-tools workspace bootstrap --profile runtime
uv run polisyos-tools workspace verify --skip-doctor
uv run polisyos --version
```

This runtime bootstrap follows the full contributor setup, including the
frontend workspace and doctor checks. For backend-only setup, follow the
[Installation guide](docs/how-to/install.md#backend-only-onboarding).

The contributor baseline is Python `3.14.x`, Node `22.x`, and `uv 0.9.21` as the
canonical Python environment manager, with pnpm `10.33.2` for frontend work.
Use `uv run polisyos-tools workspace verify --backend-only --skip-doctor` for
the backend fast gate. For a heavier local check closer to CI, use
`uv run polisyos-tools workspace ci-parity --skip-browser`.

The public Foundry calls consume persisted, validated inputs. The variables
below represent inputs prepared from an admitted application context. For a
bounded runnable demonstration, see
[Getting Started](docs/tutorials/getting-started.md). A successful
compile/execute result does not establish policy validity, production data
admission, Scientist governance or publication authority.

```python
from polisyos.foundry import compile, execute

compiled = compile(store, compile_request)
if not compiled.ok or compiled.exec_plan_ref is None:
    raise RuntimeError(compiled.notes)

executed = execute(
    store,
    execute_request.model_copy(
        update={
            "exec_plan_ref": compiled.exec_plan_ref,
            "input_bindings_ref": input_bindings_ref,
            "registry_bundle_ref": registry_bundle_ref,
        }
    ),
)
print({"compiled": compiled.ok, "executed": executed.ok})
```

## Project Structure

| Directory                 | Purpose                                                |
| ------------------------- | ------------------------------------------------------ |
| `src/polisyos/ir/`        | Intermediate Representation: types, schemas, contracts |
| `src/polisyos/foundry/`   | JAX compute engine, calibration, agent simulation      |
| `src/polisyos/scientist/` | Orchestration: workflows, governance, nodes            |
| `src/polisyos/lex/`       | Legal corpus processing, NormPack, interventions       |
| `src/polisyos/fabric/`    | Data connectors, profiles, world store                 |
| `src/polisyos/runtime/`   | HTTP API, dashboard, control plane                     |
| `schemas/`                | JSON Schema snapshots used as ABI checkpoints          |
| `benchmarks/`             | Performance and correctness benchmarks                 |
| `docs/`                   | Documentation in Diataxis structure                    |

## Public Entry Points

| Surface                | Start here                                                                                                                      | Stability                                                                                     |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| Python package facades | `polisyos.ir`, `polisyos.core`, `polisyos.fabric`, `polisyos.foundry`, `polisyos.scientist`, `polisyos.runtime`, `polisyos.lex` | Listed in [Public Surface](https://deniskopylov.github.io/polisyos/reference/public-surface/) |
| Runtime API            | `polisyos.runtime.http.app:create_runtime_api_app`, `schemas/runtime_api_v1.openapi.json`                                       | Governed by the Runtime API contract check                                                    |
| CLI                    | `polisyos-tools`, `polisyos`, `polisyos-foundry`, `polisyos-causal-capabilities`                                                | Generated in [Tools Reference](https://deniskopylov.github.io/polisyos/reference/tools/)      |
| Frontend consumers     | `packages/runtime-api-client`, `apps/runtime-dashboard`, `apps/runtime-reference-shell`                                         | Governed by runtime contract and frontend contract fixtures                                   |

## Dependency Boundaries

PolicyOS treats `policy-engine/` as the product root. `src/polisyos/ir/` owns
contract vocabulary, `src/polisyos/core/` owns shared platform primitives,
`src/polisyos/fabric/` owns data access, `src/polisyos/foundry/` owns compile
and execute, `src/polisyos/scientist/` owns workflow/governance orchestration,
and `src/polisyos/runtime/` owns delivery. Boundary expectations are enforced
through `architecture/imports/policy.toml`, the public-surface inventory, and the architecture
guardrail commands listed below.

## Development Setup

```bash
python3 -m tools.cli workspace bootstrap
python3 -m tools.cli workspace doctor
python3 -m tools.cli workspace verify --backend-only
uv run --extra docs python -m mkdocs serve
```

## Contributor Command Map

```bash
python3 -m tools.cli workspace bootstrap
python3 -m tools.cli workspace doctor
python3 -m tools.cli workspace verify
python3 -m tools.cli workspace acceptance-audit
uv run polisyos-tools architecture guardrails check
uv run polisyos-tools architecture scaffold --help
uv run --extra runtime --extra ml polisyos-tools runtime check-runtime-api-contract
uv run --extra ml polisyos-tools diagnostics gen-schema --check
```

## If You Need to Change X, Start Here

| Change                                    | Start here                                                                                                                                                    |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Public package facade / supported imports | `architecture/public_surface/contract.toml`, `src/polisyos/*/__init__.py`, `docs/reference/public-surface.md`                                                 |
| Generated contract artifact               | `architecture/generated_artifacts.toml`, `docs/reference/generated-artifacts.md`, then the source generator                                                   |
| New connector                             | `uv run polisyos-tools architecture scaffold connector --name MySource --type REST --dry-run`, `docs/connectors/CONTRIBUTING.md`                              |
| New governance pass                       | `uv run polisyos-tools architecture scaffold governance-pass --name my_pass --output ... --test-output ... --dry-run`, `docs/how-to/write-governance-pass.md` |
| New runtime route                         | `uv run polisyos-tools architecture scaffold runtime-route --name my_route --output ... --dry-run`, `src/polisyos/runtime/http/routes/README.md`              |
| New benchmark                             | `uv run polisyos-tools architecture scaffold benchmark --suite causal --name my_case --output ... --dry-run`, `docs/how-to/run-benchmarks.md`                 |
| New subsystem / major surface             | `docs/reference/ratchet-policy.md`, `uv run polisyos-tools architecture scaffold package-readme --module ... --output ... --dry-run`                          |
| Repo-wide acceptance closeout             | `docs/reference/operations/platform-acceptance-audit.md`, `python3 -m tools.cli workspace acceptance-audit`                                                   |
| New ADR / runbook                         | `uv run polisyos-tools architecture scaffold adr ...` or `uv run polisyos-tools architecture scaffold runbook ...`                                            |

## Documentation

| Section                   | Path                                                                                                                 |
| ------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| Docs Site                 | [PolicyOS Documentation](https://deniskopylov.github.io/polisyos/)                                                   |
| Tutorials                 | [Tutorials](https://deniskopylov.github.io/polisyos/tutorials/)                                                      |
| How-to                    | [How-to Guides](https://deniskopylov.github.io/polisyos/how-to/)                                                     |
| Reference                 | [Reference](https://deniskopylov.github.io/polisyos/reference/)                                                      |
| Explanation               | [Explanation](https://deniskopylov.github.io/polisyos/explanation/)                                                  |
| ADRs                      | [ADRs](https://deniskopylov.github.io/polisyos/adr/)                                                                 |
| Public Surface            | [Public Surface](https://deniskopylov.github.io/polisyos/reference/public-surface/)                                  |
| Generated Artifacts       | [Generated Artifacts](https://deniskopylov.github.io/polisyos/reference/generated-artifacts/)                        |
| Ratchet Policy            | [Ratchet Policy](https://deniskopylov.github.io/polisyos/reference/ratchet-policy/)                                  |
| Platform Acceptance Audit | [Platform Acceptance Audit](https://deniskopylov.github.io/polisyos/reference/operations/platform-acceptance-audit/) |

## License

The [proprietary license](LICENSE) permits reading, private study copies,
static analysis and review. Running, testing, modifying, deploying or
redistributing PolicyOS requires the owner's prior written permission,
subject to the independent rights in section 4.
