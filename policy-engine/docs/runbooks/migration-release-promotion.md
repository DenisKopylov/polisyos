Current criterion-scope correction (research source: `docs/research/e02-cloud-test-plan/integration/reviews/original-criteria-errata-2026-10-06.md`). B109 is fast/direct comparator acceptance; the served provider is additional capability. B111 keeps invalid-state/partial-denominator/finite-or-unavailable semantics; schema-v3 migration and finite-positive underflow are separately scoped. Historical outcomes and status counts below are retained.

# Migration Release Promotion

Related contracts: `ops/migrations/migration-contracts.toml`,
`ops/release/deployment-topology.toml`, and
`ops/release/promotion-gates.toml`.

Owner: `@platform-owners`
Historical validation receipt (as recorded by this page): `2026-05-06` — Phase 5.6 migration and release-topology contracts; this is not a fresh rollout validation.
Evidence path: release candidate evidence bundle plus the owning migration class README under `ops/migrations/`.
Rollback path: hold promotion, keep the previous artifact/config pair active, and use the affected surface runbook for recovery.

## Admission before and after first publication

Apply this rule to the DB, local state, API and stored artifacts. Before the
first release, migrate the entire prepared set into one generation. Drafts
do not create a compatibility window. Only the selected version may be
read or written by the serving application. Verify this with the real
consumers before activation. A current JSON shape or a helper exit code
alone cannot establish eligibility.

The release workflow runs the compatibility check with --fail-on-contract-errors
against the prepared fragment directory. For a structured breaking change to
runtime state, persisted artifacts or schema ABI, that check also calls the
migration promotion gate. It reports the selected fragment, change, contract
and blockers. A generation without a verifier stays blocked. Metadata-only
inventory reports do not authorize promotion. Changes omitted from the
prepared snapshot and undeclared impacts need separate source review.

After publication, only the offline forward migrator may take a previously
published version as migration input. Register one responsible owner, the
exact pair and a deterministic conversion before upgrading the runtime.
Keep historical originals available for audit under their original rules.
A request to serve two versions needs a separate decision covering affected
clients, the measured overlap and a removal date.

| Translation result | Operator action | Eligible for activation |
| --- | --- | --- |
| Complete and uniquely resolved | Reconcile every input, reference and outcome against the verified copy. Replay the same operation and test recovery. | Only after all checks and the release owner's decision. |
| Partial | Preserve the source and each limitation, identify the missing inputs and rerun from the verified copy. | Hold the generation. |
| Incompatible or unsupported | Report family, observed version, intended version and reason before writing output. | Hold until an approved path exists. |
| Ambiguous or missing origin | Retain the alternatives or missing evidence for owner review. Never guess a version, tenant or authority. | Hold until the source and a single path are established. |

A complete translation can faithfully retain a partial or contested
**source decision**. Translation success never promotes that decision.
Record input and output content digests, source and target references,
manifest profiles, owner, rule and converter versions in the migration
receipt. Verify a separate copy, run a dry run, reconcile identities,
counts and content, prove an idempotent replay, resume after interruption
and rehearse restore of the previous coherent generation. Require a
signature only where the active release owner requires it. A missing
check keeps the current generation in place.

<!-- BEGIN POLICYOS GENERATED: migration-receipt-lifecycle -->
## Current migration contract and receipt

This generated section binds the published guidance to the current migration model, persistence path, converter, replay store, and migration contract. A changed source fingerprint makes this section stale until regenerated and reviewed.

### Registered migration classes

| Class | Owner | Runtime | Draft | Legacy | Release gate | Operator docs |
| --- | --- | --- | --- | --- | --- | --- |
| db | team-platform | published_current_only | offline_forward_migrator_only | forward_migrator_before_runtime_update | ops/release/promotion-gates.toml#db_migration_review | ["ops/migrations/db/README.md","docs/runbooks/migration-release-promotion.md"] |
| runtime_state | team-ops | published_current_only | offline_forward_migrator_only | forward_migrator_before_runtime_update | ops/release/promotion-gates.toml#runtime_state_migration_review | ["ops/migrations/runtime_state/README.md","docs/reference/local-runtime-state.md","docs/runbooks/migration-release-promotion.md","docs/runbooks/replay-or-restore.md"] |
| api_schemas | team-runtime | published_current_only | offline_forward_migrator_only | forward_migrator_before_runtime_update | ops/release/promotion-gates.toml#api_schema_compatibility | ["ops/migrations/api_schemas/README.md","docs/reference/api/migration-guide.md","docs/how-to/manage-schemas.md","docs/runbooks/migration-release-promotion.md"] |
| ir | team-ir | published_current_only | offline_forward_migrator_only | forward_migrator_before_runtime_update | ops/release/promotion-gates.toml#ir_migration_review | ["ops/migrations/ir/README.md","docs/reference/ir/schema-catalog.md","docs/how-to/add-schema-backed-ir-type.md","docs/runbooks/migration-release-promotion.md"] |

Required promotion evidence in `ops/migrations/migration-contracts.toml`: `["source_provenance","database_sequence_precondition","deterministic_transform","content_bound_receipt","verified_copy","dry_run","reconciliation","idempotent_repeat","recovery","restore"]`.

### Helper bindings in the current contract

| Artifact | Owner | Route | Version pairs | Class | CLI | Implementation | Source file |
| --- | --- | --- | --- | --- | --- | --- | --- |
| policy_ir | team-ir | versioned | [["1.0","1.0"]] | ir | polisyos-tools migrations migrate policy_ir | polisyos.ir.migrations.migrate_policy_ir | src/polisyos/ir/migrations/__init__.py |
| dataset_manifest | team-fabric | versioned | [["0.9","1.0"],["1.0","1.0"]] | api_schemas | polisyos-tools migrations migrate dataset_manifest | polisyos.fabric.identity.migrations.migrate_manifest_0_9_to_1_0 | src/polisyos/fabric/identity/migrations.py |
| run_manifest | team-runtime | path_only | [] | runtime_state | polisyos-tools migrations migrate run_manifest | polisyos.runtime.manifest_migrations.migrate_run_manifest_paths | src/polisyos/runtime/manifest_migrations.py |
| duckdb_to_postgresql | team-platform | database_copy | [] | db | polisyos-tools migrations migrate-duckdb-to-pg | tools.ops_runners.migrations.migrate_duckdb_to_pg | tools/ops_runners/migrations/migrate_duckdb_to_pg.py |

### Registered owner routes outside helper bindings

| Artifact | Owner | Version owner | Route | Implementation | Version source | Version pairs | Registry scope | Default edges | Source file |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| record_session | team-fabric | team-fabric | owner_rule | polisyos.fabric.data_plane.record_session_migration.migrate_record_session_1_to_2 | selected_manifest.artifact_schema.version | [["1.0","2.0"]] | owner_migration_function | [] | src/polisyos/fabric/data_plane/record_session_migration.py |
| data_forge_schema_graph | team-data-forge | team-data-forge | per_call_graph | polisyos.data_forge.kernel.schemas.migrations.SchemaMigrationRegistry | payload.schema_version | [] | trusted_application_instance | [] | src/polisyos/data_forge/kernel/schemas/migrations.py |

`prepare_graph` follows the registered owner. Validate and dry-run one exact graph using a caller-owned registry instance.

A missing registry creates an empty local instance; no default migration edges
are installed. Registered callbacks must explicitly carry ``schema_id`` and
``schema_version`` to each planned target version. The input is never mutated. The contract declares default edges `[]`. The standard CLI supplies no application registry. It has no production migration edge by default. A missing per-call path stops migration before writing.

### Offline environment and inactive generations

Environment preflight (`--check-environment`): Check the installed migrations extra against uv and report the running interpreter.

This is a read-only preflight for a checkout with an external virtual
environment. It never resolves an alternative lock or installs packages.
Run the worker with isolated Python and a separately enforced network policy.

| MigrationEnvironment field |
| --- |
| profile |
| project_sha256 |
| python |
| platform |
| deps_lock_hash |
| components |

| Environment input (raw bytes) | SHA-256 |
| --- | --- |
| pyproject.toml | 4c71028aced557721345961dd6a8dc4ddd373a1b748ed3bf02fc899fe159ce16 |
| uv.lock | f5f51b705b7a83ccdde0b40e7271a06fdaf65180f070a0d7fb7b64cf28cce1f4 |

Generation options registered under the isolated generation group: `["--actor","--batch-size","--dry-run","--event-time","--expected-database","--expected-plan","--generation","--pg-dsn-env","--record-time","--source-cas","--tenant-id"]`. Other CLI options include environment preflight `["--check-environment"]`.

Execute the dry-run plan, sealing only a fully reconciled inactive generation.

The original plan remains the replay anchor across interrupts and repeats.
A completed generation is verified from the source, current owners, selected
artifacts and destination. No success marker, current pointer or target is
synthesized by a dry run.

The plan records activation as `not_requested` and ends in `reconciled_inactive` after reconciliation. The documentation generator does not execute the environment check or a migration.

Promotion readiness is separately `blocked` with blockers `["source_provenance: no bound per-generation verifier is available","database_sequence_precondition: no bound per-generation verifier is available","deterministic_transform: no bound per-generation verifier is available","content_bound_receipt: no bound per-generation verifier is available","verified_copy: no bound per-generation verifier is available","dry_run: no bound per-generation verifier is available","reconciliation: no bound per-generation verifier is available","idempotent_repeat: no bound per-generation verifier is available","recovery: no bound per-generation verifier is available","restore: no bound per-generation verifier is available"]`; conversion and an inactive generation do not authorize activation or source admission.

### Selected local record-session rule and lifecycle

| Rule property | Value |
| --- | --- |
| converter | polisyos.fabric.data_plane.record_session_migration.migrate_record_session_1_to_2 |
| family | record_session |
| owner | team-fabric |
| source_version | 1.0 |
| target_version | 2.0 |
| version | request-identity/1 |

The selected `record_session` rule uses the registered owner route `polisyos.fabric.data_plane.record_session_migration.migrate_record_session_1_to_2`. Owner routes are a separate contract from the helper-binding CLI census; this route does not grant use of the source material.

For an existing CAS source, `--source-cas` reads the exact selected RecordSession manifest and payload through the selected-session reader; the input ArtifactRef alone does not establish the source profile.

The `polisyos.runtime.MigrationReceipt` receipt records an offline conversion. Only the owner may authorize use of the migrated material.

| Receipt field | Value |
| --- | --- |
| Artifact kind | runtime.migration_receipt |
| Outcome | ["converted","blocked","error"] |
| Source statuses | ["current","active","stale","partial","contested","revoked","reissued","superseded","withdrawn","warning","review_required","requires_human_review","blocked","limited","admissible","publishable"] |
| Prohibited uses | ["source_admission","publication","execution"] |

**`migrate_record_session`**

Migrate one selected v1 capture and persist the receipt as a separate audit artifact.

An unreadable source, unknown status or missing owner cannot be attested.
A known source with an untranslatable request retains only a refusal.

**`read_migration_history`**

Reopen a selected migration audit without granting current use.

RecordSession receipts are replayed through their checked owner. Generic
document receipts establish only the exact source/target CAS views and the
restricted audit event recorded between them; current-rule applicability
still belongs to ``verify_document_migration``.

**`verify_migration`**

Replay an observed conversion under an independently selected current rule.

This returns a target for migration reconciliation only. Reissue of any
assertion in it still requires the evidence owner's current decision.

### Receipt schema

Schema SHA-256 `c831f088b71eeb29c3072c36d02354cdfced095c8bdb074eac76b4d7f1954315`. Model owner SHA-256 `5bcf417505e49dbec154df377cf57fbff54b60f7c615473923ecbc080eb81f2a`. Persistence source and syntax tree SHA-256 `32a56cf616ff99b15453608606288877d47e0c6bb751953d091eee1225542cfd` / `d58c75d6015a8ade1b03c75ba058f3758f7f275d04f75a8819870fa6f409f466`. Migration contract SHA-256 `86999fc77b4c4d0e237268d152a077c993b7ad1caea6df1ae21963d02810d960`.

??? example "Complete receipt schema"

    ```json
    {
      "$defs": {
        "ArtifactID": {
          "description": "Represent a normalized CAS identifier in `sha256:<64hex>` form.\n\nThe `sha256:` prefix and lowercase 64-hex digest are part of the stable ABI\nused in manifests, runtime URLs, CLI arguments, and signature statements.",
          "maxLength": 71,
          "minLength": 71,
          "pattern": "^sha256:[0-9A-Fa-f]{64}$",
          "title": "ArtifactID",
          "type": "string"
        },
        "MigrationEnvironment": {
          "additionalProperties": false,
          "description": "Record the offline interpreter, lock and actual components of the selected route.",
          "properties": {
            "components": {
              "items": {
                "$ref": "#/$defs/_Component"
              },
              "minItems": 1,
              "title": "Components",
              "type": "array"
            },
            "deps_lock_hash": {
              "$ref": "#/$defs/_Digest"
            },
            "platform": {
              "$ref": "#/$defs/_Text"
            },
            "profile": {
              "enum": [
                "migrations",
                "local_rehearsal"
              ],
              "title": "Profile",
              "type": "string"
            },
            "project_sha256": {
              "$ref": "#/$defs/_Digest"
            },
            "python": {
              "$ref": "#/$defs/_Text"
            }
          },
          "required": [
            "profile",
            "project_sha256",
            "python",
            "platform",
            "deps_lock_hash",
            "components"
          ],
          "title": "MigrationEnvironment",
          "type": "object"
        },
        "MigrationMaterial": {
          "additionalProperties": false,
          "description": "Pin both raw bytes and a single versioned view of those bytes.",
          "properties": {
            "payload_sha256": {
              "$ref": "#/$defs/_Digest"
            },
            "ref": {
              "$ref": "#/$defs/SelectedArtifactRef"
            },
            "schema_name": {
              "$ref": "#/$defs/_Text"
            },
            "schema_version": {
              "$ref": "#/$defs/_Text"
            }
          },
          "required": [
            "ref",
            "schema_name",
            "schema_version",
            "payload_sha256"
          ],
          "title": "MigrationMaterial",
          "type": "object"
        },
        "MigrationRefusal": {
          "additionalProperties": false,
          "description": "Preserve a blocked or failed attempt without an apparent target.",
          "properties": {
            "outcome": {
              "enum": [
                "blocked",
                "error"
              ],
              "title": "Outcome",
              "type": "string"
            },
            "reason": {
              "$ref": "#/$defs/_Text"
            }
          },
          "required": [
            "outcome",
            "reason"
          ],
          "title": "MigrationRefusal",
          "type": "object"
        },
        "MigrationRule": {
          "additionalProperties": false,
          "description": "Identify the registered transformation, separately from the wire schema.",
          "properties": {
            "converter": {
              "$ref": "#/$defs/_Text"
            },
            "family": {
              "$ref": "#/$defs/_Text"
            },
            "owner": {
              "$ref": "#/$defs/_Text"
            },
            "source_version": {
              "$ref": "#/$defs/_Text"
            },
            "target_version": {
              "$ref": "#/$defs/_Text"
            },
            "version": {
              "$ref": "#/$defs/_Text"
            }
          },
          "required": [
            "family",
            "owner",
            "converter",
            "version",
            "source_version",
            "target_version"
          ],
          "title": "MigrationRule",
          "type": "object"
        },
        "MigrationStatus": {
          "additionalProperties": false,
          "description": "Retain one source observation at its original location, without composing verdicts.",
          "properties": {
            "location": {
              "$ref": "#/$defs/_Text"
            },
            "status": {
              "enum": [
                "current",
                "active",
                "stale",
                "partial",
                "contested",
                "revoked",
                "reissued",
                "superseded",
                "withdrawn",
                "warning",
                "review_required",
                "requires_human_review",
                "blocked",
                "limited",
                "admissible",
                "publishable"
              ],
              "title": "Status",
              "type": "string"
            }
          },
          "required": [
            "location",
            "status"
          ],
          "title": "MigrationStatus",
          "type": "object"
        },
        "MigrationSuccess": {
          "additionalProperties": false,
          "description": "Represent a completed conversion only.",
          "properties": {
            "outcome": {
              "const": "converted",
              "title": "Outcome",
              "type": "string"
            },
            "target": {
              "$ref": "#/$defs/MigrationMaterial"
            }
          },
          "required": [
            "outcome",
            "target"
          ],
          "title": "MigrationSuccess",
          "type": "object"
        },
        "SelectedArtifactRef": {
          "additionalProperties": false,
          "description": "Require a concrete immutable CAS manifest profile at this boundary.",
          "properties": {
            "artifact_id": {
              "$ref": "#/$defs/ArtifactID"
            },
            "kind": {
              "title": "Kind",
              "type": "string"
            },
            "manifest_profile_sha256": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Manifest Profile Sha256",
              "type": "string"
            },
            "media_type": {
              "title": "Media Type",
              "type": "string"
            }
          },
          "required": [
            "artifact_id",
            "kind",
            "media_type",
            "manifest_profile_sha256"
          ],
          "title": "SelectedArtifactRef",
          "type": "object"
        },
        "_Component": {
          "pattern": "^[a-z0-9][a-z0-9.-]*==[^=\\s]+$",
          "type": "string"
        },
        "_Digest": {
          "pattern": "^sha256:[0-9a-f]{64}$",
          "type": "string"
        },
        "_Text": {
          "minLength": 1,
          "pattern": "\\S",
          "type": "string"
        }
      },
      "additionalProperties": false,
      "description": "Record a single migration event. Its selected CAS reference is its external ID.",
      "properties": {
        "actor": {
          "$ref": "#/$defs/_Text"
        },
        "audience": {
          "const": "migration_auditor",
          "title": "Audience",
          "type": "string"
        },
        "cell_id": {
          "anyOf": [
            {
              "$ref": "#/$defs/_Text"
            },
            {
              "type": "null"
            }
          ],
          "default": null
        },
        "environment": {
          "$ref": "#/$defs/MigrationEnvironment"
        },
        "event_time": {
          "format": "date-time",
          "title": "Event Time",
          "type": "string"
        },
        "may_not_use_for": {
          "maxItems": 3,
          "minItems": 3,
          "prefixItems": [
            {
              "const": "source_admission",
              "type": "string"
            },
            {
              "const": "publication",
              "type": "string"
            },
            {
              "const": "execution",
              "type": "string"
            }
          ],
          "title": "May Not Use For",
          "type": "array"
        },
        "origin": {
          "$ref": "#/$defs/_Text"
        },
        "purpose": {
          "const": "migration_verification",
          "title": "Purpose",
          "type": "string"
        },
        "record_time": {
          "format": "date-time",
          "title": "Record Time",
          "type": "string"
        },
        "result": {
          "discriminator": {
            "mapping": {
              "blocked": "#/$defs/MigrationRefusal",
              "converted": "#/$defs/MigrationSuccess",
              "error": "#/$defs/MigrationRefusal"
            },
            "propertyName": "outcome"
          },
          "oneOf": [
            {
              "$ref": "#/$defs/MigrationSuccess"
            },
            {
              "$ref": "#/$defs/MigrationRefusal"
            }
          ],
          "title": "Result"
        },
        "rule": {
          "$ref": "#/$defs/MigrationRule"
        },
        "schema_version": {
          "const": "1.0",
          "title": "Schema Version",
          "type": "string"
        },
        "source": {
          "$ref": "#/$defs/MigrationMaterial"
        },
        "source_statuses": {
          "items": {
            "$ref": "#/$defs/MigrationStatus"
          },
          "title": "Source Statuses",
          "type": "array"
        },
        "tenant_id": {
          "$ref": "#/$defs/_Text"
        }
      },
      "required": [
        "schema_version",
        "source",
        "rule",
        "environment",
        "actor",
        "origin",
        "tenant_id",
        "audience",
        "purpose",
        "may_not_use_for",
        "event_time",
        "record_time",
        "source_statuses",
        "result"
      ],
      "title": "MigrationReceipt",
      "type": "object"
    }
    ```

MigrationEnvironment schema SHA-256 `fd2dcc5dbbb643955c8e8a4d22c90bf9a84511df5f123dbcd8c0ce3861afeb0b`. The source manifest below binds CLI, generation, environment, resolver, bridge and registered converter files; environment inputs are hashed from raw bytes.

### Selected input fingerprints

| Owner input | SHA-256 |
| --- | --- |
| schemas/runtime_api_v1.openapi.json | bb28755387f01289606a93c173345f08965e08c6bea7a5ad78add6c1a56b686c |
| src/polisyos/runtime/http/services/human_decision_contracts.py | 521084897fe23670567c19427e83203d098a113a6cf4346fab3566be52ac604e |
| src/polisyos/runtime/http/routes/human_decisions.py | 841a4e6a0b2d83d05e8f828a3e6c3b967ccac6d8c0cbc7509dc10d5849c5581d |
| src/polisyos/core/contracts/migration.py | 5bcf417505e49dbec154df377cf57fbff54b60f7c615473923ecbc080eb81f2a |
| src/polisyos/core/contracts/owned_attempt_anchor.py | 8aac55d69983ad38e99a3bf6de3674a1f227f074d3e077a7734557ab64c30e1b |
| src/polisyos/core/artifacts/manifest.py | cdcc887c965b2d7931306b74e5a88e39b761c82eb463c9438f61f43c6320e0bd |
| src/polisyos/core/artifacts/ids.py | aa5afce546e366cee7a2c18e0d8a4045a001279f3ea8aa43e06bd72ffa2d7e59 |
| src/polisyos/runtime/persistence/migration.py | 32a56cf616ff99b15453608606288877d47e0c6bb751953d091eee1225542cfd |
| src/polisyos/fabric/data_plane/record_session_migration.py | 51f4df9c57d920ce52706e2e70ee39747cb8418d92235e4b896f99213c5d86e8 |
| src/polisyos/fabric/data_plane/replay_store.py | c995093776c93000cda7798e22c152d0d769976a318b3282c1765cf2b182f138 |
| ops/migrations/migration-contracts.toml | 86999fc77b4c4d0e237268d152a077c993b7ad1caea6df1ae21963d02810d960 |
| tools/ops_runners/migrations/contracts.py | 291b3acf73da14e75904296cf8810b485efeafe3c4eeffa6b0e408b4b82955ff |
| tools/ops_runners/migrations/migrate.py | b0dd7969a43900c83aeb870fe1c0ee4f1ce2fbd0cc7423277f310736507a6aeb |
| tools/ops_runners/migrations/generation.py | 5ca83b833f553b579d71e7baa94f6ca0f29aa8e887d8ea6f20ea55003cbdaa4d |
| tools/ops_runners/migrations/environment.py | e8edb1b08196e057a26a389b417c4a302d5d07fda13e8005a987b8825b3a3289 |
| tools/ops_runners/migrations/session.py | 0df14ee746ae922ccc295cf4c49a8adac9a4c1b65c5c5f959d00d35210115cdb |
| tools/ops_runners/migrations/data_forge.py | 8571bf05641c8de7fa1e180dcacda54c34f87b2a3a913fd118781fe523d89d33 |
| tools/ops_runners/migrations/references.py | e8746d2c21ac39e74f975038c5c5c26bcc5fb7f5f68bd225a3045709e16c3cac |
| tools/ops_runners/migrations/selected_session.py | 65f5f4375abd95b2297dae7183290ce10540099323641ce5493f5cba9b5b9c12 |
| src/polisyos/core/artifacts/store.py | 02ebe1cdbf3c58f1ff94393d8f046c1c1b2817e484a432be58e8e28201ce502b |
| src/polisyos/data_forge/kernel/schemas/migrations.py | 51fc6ebacfdbe3c310ccc45ac152fd484c9d97fd13dd3e5c4f5107531051d4b2 |
| src/polisyos/fabric/identity/migrations.py | 4b98c26cb9e2b105417c88a001b9107ceb4f5295fc980f605d1105c8ee5123b9 |
| src/polisyos/ir/migrations/__init__.py | 0b53a71e9b145a1422e7e745fb80e4607df308a42824341a667d6609dc930da0 |
| src/polisyos/runtime/manifest_migrations.py | 5271322b277c106141cb003a311672ec5d71242ea795f66190e3d57910ef256e |
| tools/ops_runners/migrations/migrate_duckdb_to_pg.py | bec5eb5d66d31abf0bd51bda66dbe4d4764284b045185732eb045d96b39cbaa3 |

Regenerate only these contract blocks with `uv run --offline python -m tools.quality.validation.check_docs_accuracy --write-contract-docs --repo-root .`. Migration execution and approval are separate operations.
<!-- END POLICYOS GENERATED: migration-receipt-lifecycle -->

## Symptom

- a release candidate changes DB schema, runtime-state format, API schema
  including Runtime API/OpenAPI, IR schema, or persisted artifact schema;
- staging promotion is blocked by a migration review gate;
- production promotion needs operator action that is not yet documented;
- a migration helper exists, but the owning operational contract does not name
  its class, release gate, or rollback expectations.

## Likely Causes

- migration implementation landed without updating `ops/migrations/**`;
- OpenAPI, generated client, or IR snapshot changed without compatibility
  classification;
- runtime-state cleanup or reader behavior changed without a verified forward path;
- persisted artifacts require a helper run, but release evidence does not tell
  operators when and how to run it.

## Timeline Capture Expectations

Record:

- release candidate version, commit SHA, and artifact IDs;
- affected migration class: `db`, `runtime_state`, `api_schemas`, or `ir`;
- compatibility classification: additive, compatible-breaking, or breaking;
- exact helper command, dry-run output location, and owner approval;
- rollback or hold decision with UTC timestamp.

## First Triage Steps

1. Identify the changed migration class in
   `ops/migrations/migration-contracts.toml`.
2. Confirm the class README exists and describes operator checks for the changed
   surface.
3. Confirm the relevant gate in `ops/release/promotion-gates.toml` names the
   required evidence.
4. For Python helpers, confirm the `helper_binding` entry maps the CLI artifact
   to the migration class and contract path.
5. If the change is breaking, stop promotion until release notes,
   migration-guide material, and this runbook cover the operator action.

### E02 persisted-artifact compatibility

For E02 N4 outcome-binding and DataSnapshot owner-lineage persisted-artifact changes, follow the
[E02 Persisted Artifact Compatibility and Recovery runbook](e02-persisted-artifact-compatibility.md)
for exact selected-profile reads, authorized new-diagnostic requests, and the
owner-specific replacement boundary. It distinguishes fresh Runtime consumer
admission from generic artifact inspection and does not authorize rewriting
historical CAS bytes.

### Runtime API strict-reader changes

For a response field that the candidate server emits unconditionally, classify
the change as breaking when an existing strict response reader rejects the new
field. An optional OpenAPI property alone does not create a runtime compatibility
window. For `POST /api/v1/lineage/batch`, the candidate has no legacy omission
mode: upgrade strict Python decoders and regenerate/deploy the runtime client
and dashboard readers while the prior server still omits
`lineage_resolutions`, then record and verify the supported consumer set before
server promotion.

If the consumer inventory or consumer-first sequence cannot be established,
hold promotion. Do not infer a two-minor rollout window from generated-family
metadata; no such response behavior exists in this candidate. This runbook does
not establish external consumer adoption or authorize the rollout.

### Capacity and program recovery

1. Keep the previous application, client, dashboard and state together.
   Record the source and target versions and a restorable copy before changing
   any live reader. Preserve the original case and its references.
2. Run the [client checks](../reference/api/migration-guide.md#capacity-reports-and-reviewed-programs).
   Inspect one legacy unselected entry, one reviewed program and one menu of
   reviewed programs. In a fresh process compare the selected identities and
   limitations before and after recovery. Removing a required source must stop
   the affected comparison without changing the original review.
3. If either generation cannot read its corresponding state, hold activation.
   Restore the previous verified combination and isolate the interrupted copy
   for replay. A reader restricted to registry 1.1 cannot consume a 1.4 menu.
   Never rewrite its version or discard extra choices to make it readable.
4. Record independent evidence for the selected generation before promotion.
   Local fixture replay and a regenerated OpenAPI snapshot do not establish
   deployment approval or adoption by external clients.

## Rollback / Mitigation

- Hold promotion before applying a breaking migration to production.
- Keep the previous artifact/config pair live until dry-run evidence and owner
  approval are present.
- For DB changes, do not run rollback SQL unless `db/README.md` and the release
  incident owner both classify it as emergency rollback.
- For runtime-state changes, restore the verified previous generation
  with its matching application. Preserve the interrupted copy for review.
- For API/OpenAPI generated clients and IR schema snapshots, roll back those
  generated surfaces together with the code that produced them. This applies
  to generated clients and snapshots; it does not authorize rewriting
  persisted artifact bytes. Follow the owning migration-class README for
  persisted-artifact recovery.

### B111 Scientist frontier artifact v3

The following constraints describe the existing replay implementation.
Its two-version reader is an open migration dependency. Until the owner
provides a single serving format and a separate historical replay path,
keep the affected generation on hold.

For `PolicyFrontierReport` and `RejectedAlternativesSummary`, follow the
IR migration guidance in `ops/migrations/ir/README.md`, under “Scientist Frontier
Artifact v3 (B111)”.
The migration-class name `ir` and release-fragment value
`persisted-artifact-format` are separate vocabularies for this change. Schema
v2 was unissued and is rejected; the supported persisted dialects are v1 and
v3, with v1 historical bytes replayed exactly.

Before the first v3 write, hold deployment until every consumer is confirmed
v1/v3-capable. Use a reader-only compatible release or a coordinated no-write
interval before deploying the v3 writer; this slice has no separate
writer-disable switch. If that sequence cannot be established, hold release.
After v3 bytes exist, do not downgrade any consumer to a strict v1-only reader.
Keep v1/v3-capable readers available and repair forward, or hold affected
consumers until compatibility is restored. Do not delete, rewrite, restamp, or
reissue v3 or historical artifacts as a rollback substitute.

The v3 DTO validator can check independently supplied source/unknown
identities, but the ordinary `PolicyArtifactBuilder._build_frontier_report`
path copies the registry projection into the source field and supplies no
independent unknown set. That self-derived equality is not a served
source-population reconciliation and cannot detect candidates omitted before
registry projection. The external candidate-universe and deployed
artifact/reader inventories are not established.

The `ir_migration_review` contract has not accepted B111's no-rewrite
compatibility path or resolved its IR-only operator-doc requirements for these
Scientist DTOs. **Promotion remains held** until the migration owners accept
the no-rewrite evidence contract and the required owner-bound inventory and
compatibility evidence are recorded. A tracked-tree census or this
documentation does not establish deployed-store contents or reader versions.

## Escalation Owner

- primary: `@platform-owners`;
- DB: `@platform-owners`;
- runtime-state and Runtime API: `@runtime-owners`;
- IR: `@ir-owners`;
- persisted artifacts/data-plane: affected component owner joins the review.

## Follow-up Checklist

- owning `ops/migrations/<class>/README.md` updated;
- `helper_binding` updated for any Python migration helper;
- release notes include migration and compatibility notes;
- migration-guide or schema docs explain consumer/operator action;
- promotion gate evidence links to dry-run, backup, or compatibility fixture
  output;
- post-release cleanup date and owner are recorded when temporary dual-read
  behavior is introduced.
