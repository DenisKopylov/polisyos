# tools/ops_runners/migrations

Operational and format migrations for artifacts and data stores.
Canonical contracts live in `ops/migrations/migration-contracts.toml`; helper
CLIs fail closed if their unique `helper_binding`, target class, workspace path,
or declared artifact converter cannot be resolved. The artifact CLI executes the
selected callable. Dataset manifest calls use a per-call Common migration edge,
so concurrent calls cannot replace each other's converter through the shared registry.

The contract loader selects the source checkout by module ancestry. An installed
runner without that ancestry may read the contract from the current workspace;
its source directory is not added to the installed runner's import path. The
layout check establishes neither workspace authenticity nor installed-code
provenance. The current tests exercise an installed-shaped path in the existing
editable environment; an installed wheel run remains a separate check.

Conversion, path normalization, strict target DTO validation, and provenance or
admission are separate operations; a successful conversion is not evidence that
an artifact is admissible for another use.

## Helper and support window (REQ-MIG-01-03)

The complete binding denominator for this record is the four `[[helper_binding]]`
rows of [migration-contracts.toml](../../../ops/migrations/migration-contracts.toml),
not an external-command usage census:

| Binding | Selected implementation and release boundary |
| --- | --- |
| `policy_ir` | `polisyos.ir.migrations.migrate_policy_ir`; canonical Trinity baseline `1.0`, current-version validation and unchanged mapping identity. Legacy non-Trinity inputs remain refused. |
| `dataset_manifest` | `polisyos.fabric.identity.migrations.migrate_manifest_0_9_to_1_0`; format-only `0.9 -> 1.0`, passed as a per-call `selected_edges` entry. Fabric DTO/registry admission is separate. |
| `run_manifest` | `polisyos.runtime.manifest_migrations.migrate_run_manifest_paths`; path-only Runtime 1.0 normalization, no schema-version conversion or `--to`, separate output and unchanged source bytes. |
| `duckdb_to_postgresql` | `tools.ops_runners.migrations.migrate_duckdb_to_pg`; the separate manual/operator DB runner. The artifact-helper native corpus does not qualify a production DB rollout. |

`tools.cli` registers the artifact command; `tools.ops_runners.migrations.migrate`
and `contracts.py` own dispatch and binding admission. No duplicate root `migrate.py`
is restored. Public helper lifecycle remains distinct:

| Helper/input | Observable contract |
| --- | --- |
| `as_problem_policy_model_bundle(model)`, `load_policy(model)` | Preserve the ready model's identity. |
| `migrate_policy_ir(mapping)` at `1.0` | Validate the complete Trinity bundle and return that same mapping. |
| `migrate_policy_ir_identity(mapping)` | Validate, then return a normalized Python-mode model dump including defaults. |
| `load_trinity_bundle(...)` | Return `(model, None)`; shape loading alone is not migration admission. |
| Invalid mapping with `auto_migrate=True` / `False` | `PolicyLoadError` retains respectively `Payload is not a valid TrinityBundle.` / `Unsupported policy payload for TrinityBundle loader`. |
| Malformed JSON/YAML and invalid UTF-8 samples | Explicit parser modes retain `JSONDecodeError` / YAML `ParserError`. The loader wraps undecodable bytes in `PolicyLoadError` with a `UnicodeDecodeError` cause; native CLI file decoding raises `UnicodeDecodeError`. |

[MIG-01 tests](../../../tests/unit/remediation/test_mig_01.py),
[dispatch tests](../../../tests/unit/remediation/test_migration_dispatch_contract.py),
[RunManifest consumers](../../../tests/unit/remediation/test_migration_run_manifest_consumers.py)
and [Trinity contract tests](../../../tests/contract/test_trinity_migration.py)
are the named Python caller/helper corpus for this record; the table also names the TOML
and Markdown operational bindings. External command wrappers, FQN consumers and
original historical command inputs are not supplied and are not counted as absent.
A successful current helper never retroactively validates a historical output.

The helpers are offline operator interfaces. Before first publication,
translate the whole prepared set and admit one generation. After publication,
route prior versions only through the registered forward converter before
upgrading the serving application. Apply the
[release decision table](../../../docs/runbooks/migration-release-promotion.md#admission-before-and-after-first-publication)
to every outcome. These rules do not silently retire Python call sites.
See [Fabric-owned manifest route](../../../src/polisyos/common/migrations/README.md#fabric-owned-manifest-route)
and [IR callback support](../../../src/polisyos/ir/migrations/README.md).
The shared noneditable installed I06-E run remains a separate qualification; the
source/native corpus and installed-shaped resolver test do not establish it.

## Scripts

| Script                    | What It Does                                                                                         | Status                       |
| ------------------------- | ---------------------------------------------------------------------------------------------------- | ---------------------------- |
| `migrate_duckdb_to_pg.py` | Migrates tenant-scoped tables from DuckDB to PostgreSQL (`--duckdb-path`, `--pg-dsn`, `--tenant-id`) | manual/Ops                   |
| `migrate.py`              | Migrates `policy_ir` / `dataset_manifest` / `run_manifest` between versions                          | canonical CLI/module surface |
| `contracts.py`            | Loads `ops/migrations/migration-contracts.toml` and validates helper bindings                        | contract bridge              |

## Related Directories

- `src/polisyos/common/migrations/*` and `src/polisyos/ir/migrations/*`
- `ops/migrations/{db,runtime_state,api_schemas,ir}/README.md`
- `runs/*` and JSON/YAML artifact manifests
- external DuckDB/PostgreSQL instances for data migration

## Typical Usage

```bash
uv run polisyos-tools migrations migrate-duckdb-to-pg --duckdb-path integration.duckdb --pg-dsn postgresql://... --tenant-id 11111111-1111-1111-1111-111111111111 --dry-run
uv run polisyos-tools migrations migrate policy_ir input.json output.json --to 1.0
```

For a read-only check of publication prerequisites, run
`uv run polisyos-tools migrations migrate dataset_manifest --require-promotion-ready`.
Pass the family alone, without input, output or a target version. A missing
generation verifier or incomplete evidence must return a failure. This command
does not migrate records, authorize a release or activate a generation.

## Offline migration environment

From the product root, set `UV_PROJECT_ENVIRONMENT` to a dedicated, empty
virtual environment path outside the checkout. Install once with
`uv sync --locked --no-default-groups --no-install-project --extra migrations`.
The source checkout supplies the command and the converters. Preserve its
revision alongside the lock, interpreter and emitted component versions.
After installation, deny IP networking for the worker and its children.
For an isolated local database rehearsal use a private Unix socket.

```bash
"$UV_PROJECT_ENVIRONMENT/bin/python" -EsB -m tools.cli migrations migrate dataset_manifest --check-environment
```

Run this preflight before transferring data. It checks the selected workspace
binding, the decoder, database driver and callable CAS APIs, then asks uv to
check the frozen environment offline without installing anything. It reports
the actual distributions and input digests. A matching package list cannot
attest to a migration, a successful restore or production readiness.

## Known Limitations

- YAML payloads still require `PyYAML`; the JSON migration path works without it.
- CI and contributor-facing workflows now use `polisyos-tools` as the canonical entry point.
