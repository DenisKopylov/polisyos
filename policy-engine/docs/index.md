---
search:
  boost: 1.2
---

# PolicyOS Documentation

PolicyOS is designed as a causal operating system for public policy and the
**epistemic custodian of policy justification**. Its [identity and custody
boundary](system-design-decisions/policyos-identity-and-custody-boundary.md)
defines what it owns and signs; the [north star](system-design-decisions/policy-design-causal-operating-system-north-star.md)
describes the wider design direction.

## Current end-to-end status

Use the [policy design and evidence boundaries](explanation/policy-design-evidence-boundaries.md)
to distinguish a candidate, a verified result and permission to publish. The
second cloud exercise ended with a hold. The local follow-up checked specific
repairs. It did not establish general readiness, an independent evaluation or
permission to publish. The [work plan and evidence guide](https://github.com/DenisKopylov/polisyos/tree/codex/policyos-unified/materials)
separates those outcomes and names the remaining checks.

The [October E02 snapshot](reference/e02-documentation-snapshot.md)
dates the original implementation maps. Follow each map's own revision
and evidence scope. Tutorial examples cover bounded paths. Readers can
study them under the [proprietary study license](https://github.com/DenisKopylov/polisyos/blob/codex/policyos-unified/LICENSE).
Running the software or tests requires separate permission.

## Choose a route

| If you need to… | Start here |
| --- | --- |
| Understand the system, its logic, and data flow | [Architecture](explanation/architecture.md), then [End-to-end data flow](explanation/end-to-end-data-flow.md) |
| Change a component or its documentation | [Contributor Start Here](reference/contributor-start-here.md) |
| Check a change | [Documentation checks](reference/documentation-verification.md) or the [contributor task map](reference/contributor-start-here.md) |
| Investigate a failure | [Debug a failed run](how-to/debug-failed-run.md) or [incident runbooks](runbooks/index.md) |
| Look up an API, schema, or subsystem contract | [Reference](reference/index.md) |

## System context

This diagram shows responsibility and dependency directions. It does not
establish that the full runtime chain is implemented.

```mermaid
flowchart TB
    Analyst["Analysts, operators, and API clients"]
    IdP["OIDC / JWT issuer"]
    Policy["OPA policy service"]
    Runtime["Runtime API and control plane"]
    Scientist["Scientist workflows and governance"]
    Foundry["Foundry compile/execute"]
    Fabric["Fabric connectors and world/data plane"]
    Lex["Lex corpus, NormPack, interventions"]
    IR["IR contracts, schema catalog, transport"]
    CAS["CAS, audit, signing, retention"]

    Analyst --> Runtime
    IdP --> Runtime
    Policy --> Runtime
    Runtime --> Scientist
    Runtime --> Fabric
    Runtime --> CAS
    Scientist --> Foundry
    Scientist --> Lex
    Scientist --> Fabric
    Scientist --> CAS
    Foundry --> IR
    Fabric --> IR
    Lex --> IR
    Foundry --> CAS
    Fabric --> CAS
    Lex --> CAS
```

## Inspected implementation paths

These links route to inspected maps and subsystem references. The
[E02 documentation snapshot](reference/e02-documentation-snapshot.md) records
the selected maps that need re-review; follow each child page's evidence notes
for its own scope.

| Question | Start with |
| --- | --- |
| How does an input become a persisted result and a public projection? | [Data flow](explanation/end-to-end-data-flow.md), [runtime request lifecycle](reference/runtime/current-request-lifecycle.md) |
| Which owner acquires or materializes data? | [Fabric](reference/fabric/index.md), [Data Forge data paths](reference/data-forge/current-data-paths.md) |
| Which workflow produces and consumes policy evidence? | [Scientist current workflows](reference/scientist/current-workflows.md), [governance](explanation/governance-model.md) |
| What does compilation or simulation establish? | [Foundry](reference/foundry/index.md), [IR design](explanation/ir-design.md) |
| Where do legal evidence and authority separate? | [Lex pipeline](explanation/lex-pipeline.md) |
| What reaches a dashboard or other client? | [Frontend surface map][frontend-map] |

## Maintain the documentation

Use the [contributor task map](reference/contributor-start-here.md) and
[verification contract](reference/documentation-verification.md) together:
select the affected owners, review changed claims, and run the checks for that
surface. An edit date or unchanged source bytes alone does not establish
semantic accuracy. [Ownership](reference/ownership.md) routes reviews;
[generated artifacts](reference/generated-artifacts.md) and
[repository topology](reference/repository-topology.md) identify canonical
locations. The [documentation inventory](reference/documentation-inventory.md)
tracks the bounded census.

## Decisions, work in progress and history

The [architecture overview](explanation/architecture.md) routes ratified
system-design boundaries; the repository-only `docs/system-design-decisions/README.md`
catalog also lists proposals. The [ADR index](adr/index.md) preserves each
record's declared status. Acceptance of a decision is separate from
implementation evidence. Active and accepted plans live in `docs/plans/`;
completed and superseded plans live in `docs/plans/archive/`. Reviewed
historical evidence belongs in `docs/archive/`. These repository-only trees
are separate from the published handbook.

[frontend-map]: reference/frontend/current-surface-map.md

For plain-language terms and search prompts, use the [reader vocabulary](reference/reader-vocabulary.md).
The [language policy](reference/documentation-language.md) defines canonical English
and the source-preservation and translation boundaries.
