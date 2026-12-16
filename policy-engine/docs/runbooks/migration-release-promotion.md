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
