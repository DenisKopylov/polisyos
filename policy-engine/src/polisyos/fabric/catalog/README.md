# Catalog (`polisyos.fabric.catalog`)

`catalog` - metric-level data contracts and curated source bindings for deterministic
resolve across the Fabric layer.

## Role in System

- **Depends on:** `polisyos.ir.connectors`
- **Used by:** `fabric.retrieval`, `fabric.connectors`, governance/security flows
- Defines the canonical contract IDs and the mapping from metrics to source bindings.

## Key Concepts

- **Data contracts** - canonical metric definitions with granularity and PII tiers.
- **Source bindings** - curated `metric -> dataset/profile` mappings.
- **Hash-locked validation** - detects drift between requested and stored contracts.
- **Fast lane resolve** - deterministic resolution before live discovery is needed.

## Public API

| Type/Function                | Description                                 |
| ---------------------------- | ------------------------------------------- |
| `DataContract`               | Canonical metric contract.                  |
| `DataContractRegistry`       | Registry for contract records.              |
| `MetricBinding`              | Hash-locked metric binding.                 |
| `MetricSourceMapping`              | Curated source binding.                     |
| `SourceBindingRegistry`      | Registry for source bindings.               |
| `FastLaneResolutionPolicy`   | Candidate and fallback output limits.      |
| `FastLaneResolver`           | Deterministic resolver for metric requests. |
| `FastLaneResolver.search_catalog_page()` | Resumable bounded page across metric and source-binding rows. |
| `MetricSearcher`             | Search helper for contract discovery.       |
| `load_contract_collection()` | Loads curated contract collections.         |
| `build_source_contract_requirement_bindings()` | Classifies SourceContract candidates against compiled `DataRequirementSpec` rows. |

→ Full reference: [docs/reference/fabric/index.md](../../../../docs/reference/fabric/index.md)

## Current State

- Last updated: 2026-05-23
- Files: 9 Python files
- Exports: 21

`FastLaneResolver.search_catalog_page()` returns a typed page from the metric
catalog. Its `limit` counts source-binding candidates, including when one metric
has many bindings. Use `next_cursor` to continue through remaining bindings or
past a metric with no matching source bindings; the page reports search and
result reach separately.

## Runtime Catalog Selection

Catalog-backed `DataResolveRequest` calls require an explicit
`catalog_run_profile`, or a profile selected by the runtime container's
configuration. A request may repeat the configured profile; a conflicting
request is rejected with HTTP 422. If neither is supplied, an executable
catalog source is refused with `catalog_run_profile_unresolved`; the runtime
does not assume `prod_full`. The same selected value is carried through the
natural-language retrieval and N6 acquisition paths. Selecting a run profile
controls source eligibility only; it does not establish production
currentness.

The built-in Runtime acquisition owner passes its configured
`FastLaneResolutionPolicy` to the Catalog resolver. The defaults are five
ranked candidates per need and two fallback plans. These bounds do not change
the confidence and ambiguity checks for an executable plan. Application
configuration selects the policy. Runtime requests cannot override it.

The N7 adapter maps explicit requirement geography, observation-time interval, profile
granularity, and minimum quality score into DataNeed. The caller carries the existing typed
TimeFrequency token as granularity; it does not infer a time role from an interval. Missing
scope/granularity or a bounded interval without an explicit observation-time role is refused
before Catalog access. Other unrepresented requirements remain typed limitations on the
candidate-only owner response. All controls declared by `DataDiscoverRequest` but absent
from the N7 `DataResolveRequest` contract are carried into a typed refusal before opening the
Catalog, even when their supplied value is malformed or zero. Legacy budget or availability
constraints that `DataNeed` cannot represent also refuse. A Catalog candidate or
fetch plan is not acquired or admitted evidence.
