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
| `duckdb_to_postgresql` | `tools.ops_runners.migrations.migrate_duckdb_to_pg`; the database owner, also called by generation mode. The artifact-helper native corpus does not qualify a production DB rollout. |

`tools.cli` registers the artifact command; `tools.ops_runners.migrations.migrate`
and `contracts.py` own dispatch and binding admission. No duplicate root `migrate.py`
is restored. Public helper lifecycle remains distinct:

| Helper/input | Observable contract |
| --- | --- |
| `as_problem_policy_model_bundle(model)`, `load_policy(model)` | Preserve the ready model's identity. |
| `migrate_policy_ir(mapping)` at `1.0` | Validate the complete Trinity bundle and return that same mapping. |
| `migrate_policy_ir_identity(mapping)` | Validate, then return a normalized Python-mode model dump including defaults. |
| `load_trinity_bundle(...)` | Keep the `(model, None)` return shape and delegate top-level version admission to the canonical Trinity loader; current schema only, no migration. |
| Invalid current-version shape with `auto_migrate=True` / `False` | `PolicyLoadError` retains respectively `Payload is not a valid TrinityBundle.` / `Unsupported policy payload for TrinityBundle loader`; old or future version mismatches fail in both modes. |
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

## Inactive generations

The four helpers above and two `[[owner_route]]` entries share one offline
command. Use the dedicated source environment described below. Supply an
event timestamp from the input and a fixed recording timestamp with UTC
offsets. Keep the request, source, code, contract, profile and destination
unchanged between invocations.

```bash
migrate_session() {
  "$UV_PROJECT_ENVIRONMENT/bin/python" -EsB -m tools.cli migrations migrate \
    record_session tests/_data/fabric/migrations/record_session_v1.json \
    --generation "$next" --actor offline-operator --tenant-id synthetic-only \
    --event-time 2026-10-16T09:00:01Z --record-time 2026-10-17T09:00:00Z "$@"
}
migrate_session --dry-run
migrate_session --expected-plan "$plan_sha256"
```

Set `next` to a fresh directory name under a private existing parent. Take
`plan_sha256` from the dry-run JSON. The same apply command verifies the
completed output again or resumes the pinned plan. Dry run resolves the
same input, validates the same converter output and does not initialize a
destination. A changed document, referenced payload, step, environment or
owner requires a new plan. Keep each in-progress directory exclusive to one
operator. Retain the original inputs and their access controls separately.

* `policy_ir`, `dataset_manifest` and `run_manifest` check current target
  models. Run manifests retain version 1.0 and hash every local payload under
  the declared root. Use the original working directory for relative roots.
* `record_session` validates each legacy request and independently reopens
  the selected source, target and receipt. A raw JSON import proves only the
  supplied wire shape and bytes. It cannot attest an earlier storage profile.
  For an existing store use the selected JSON ArtifactRef as input and pass
  `--source-cas` with its existing root. The reader requires the exact tenant,
  manifest profile, content digest and v1 schema before admitting that input.
  An eligible view keeps its original manifest and optional signature bytes.
  This copy does not establish the signer's authority. Sources with inputs,
  governance constraints or warnings require reissue by their owner.
* `data_forge_schema_graph` requires `--to`. A trusted application can supply
  a per-call `SchemaMigrationRegistry` through `migrate.main(argv, graph_registry=...)`.
  The standalone registry contains no production edges. Unregistered changes
  stop before output. Callbacks must be deterministic and free of side effects.
  Input files never select executable Python.
* `duckdb_to_postgresql` takes a DuckDB source path, `--expected-database`,
  `--pg-dsn-env` naming a private environment variable, a UUID tenant and
  optional `--batch-size`. Provision a separate inactive database and apply
  its schema and tenant policies beforehand. The copy transaction verifies
  duplicate-sensitive typed rows. A tenant assignment supplied only by the
  operator stays an assertion. Use a quiescent, immutable source and an isolated
  target. The transaction rejects user triggers, rewrite rules and inheritance
  on the selected tables. It binds the connected endpoint and, when available,
  the PostgreSQL system identifier. Endpoint reuse alone cannot establish a
  cluster's identity. The filesystem and PostgreSQL do not share an atomic
  commit. A change detected after commit leaves the copy inactive and requires
  reconciliation against the pinned source. The runner never selects a live database.

`plan.json` pins the request. For documents, `target.json` gives the
converted object and `selected-receipt.json` pins the restricted CAS receipt
for recovery. A database plan instead binds the source, role and exact
destination. Only a verified run writes `reconciled.json`. This evidence
covers conversion only. No run changes an active pointer or grants
publication authority. On interruption keep the existing generation active
and rerun the original pinned request. Refuse unexplained partial state.

To inspect a converted document without the original input path, call
`generation.read_reconciled_document` with the canonical generation directory,
the expected tenant, the independently retained SHA-256 of `reconciled.json`
(including the `sha256:` prefix) and the reader's exact target `ArtifactRef`.
Keep the digest and selection outside the directory being checked. A digest
computed from an untrusted directory cannot establish which generation the
operator selected. The reader opens a tenant-scoped, read-only CAS, checks
the plan and the receipt's selected source and target profiles, and compares
the payload with `target.json`. The returned event is for migration audit.
Use the owner's current rules for a new admission or publication decision.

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

- The format-only JSON helper can run without PyYAML. Generation mode checks the complete offline profile for every family.
- CI and contributor-facing workflows now use `polisyos-tools` as the canonical entry point.
