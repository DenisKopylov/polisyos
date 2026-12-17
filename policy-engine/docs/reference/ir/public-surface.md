# IR Public Surface

Related explanation: [Trinity](../../explanation/trinity.md).

> Package-level IR facades are now explicit, lazy, and export-audited.

The supported root import surface is `polisyos.ir`. The package facades below
provide predictable tooling and discovery imports without eagerly loading
whole dependency trees. Root exports and package facades describe current
supported imports; they do not imply that deprecated module paths are
registered as compatibility aliases.

Freshness: 2026-12-17
Owner: `@ir-owners`
Source of truth: `src/polisyos/ir/api.py`, `src/polisyos/ir/__init__.py`, `src/polisyos/ir/analytics/__init__.py`, `src/polisyos/ir/kernel/__init__.py`, `src/polisyos/ir/world/__init__.py`, `tests/unit/ir/test_public_surface.py`
The six counts below come from the complete package export maps in
`src/polisyos/ir/api.py` (SHA-256 `717ee84821cbe224ba27bae8baab7e423bfea9ac38bb35d960eaada7aec562ba`).
`tests/unit/ir/test_public_surface.py` checks the maps against this table, package
`__all__` values and lazy imports. The counts describe discovery and import behavior.
The reader remains responsible for validating the evidence behind a decision.
Source plan phase: D1-L4 Phase 3 public surface cleanup and hot-path import optimization.

## Facade Inventory

| Facade | Symbol count | Import policy |
| --- | --- | --- |
| `polisyos.ir.analytics` | 343 | curated lazy facade |
| `polisyos.ir.kernel` | 81 | full lazy facade |
| `polisyos.ir.loading` | 13 | owner-curated lazy facade |
| `polisyos.ir.model_layer` | 6 | owner-curated lazy facade |
| `polisyos.ir.registry` | 130 | full typed-reference lazy facade |
| `polisyos.ir.world` | 54 | full lazy facade |

Advanced or module-specific APIs should be imported from their defining
submodules, for example `polisyos.ir.analytics.causal_graph`,
`polisyos.ir.analytics.interference`, or `polisyos.ir.analytics.strategic`.

## Naming Conventions

| Pattern          | Meaning                                         | Policy                                                                                                                     |
| ---------------- | ----------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `_id`            | Stable domain identifier                        | Use for author-controlled, referential identifiers such as `policy_id`, `slot_id`, `metric_id`.                            |
| `_ref`           | Typed reference to another artifact or contract | In IR prefer `ArtifactRefModel` or typed `*Ref` classes; reserve raw `ArtifactRef` naming for core/runtime manifest types. |
| `*_key`          | Derived lookup/cache key                        | Use only for reproducible derived keys such as canonical request/cache identifiers, never for mutable business identity.   |
| `ArtifactRef`    | Runtime/core manifest name                      | Treat this as a core/runtime boundary term; IR surfaces should expose typed refs instead of untyped artifact payloads.     |
| `RegistryItemId` | Registry fragment/linker diagnostic key         | Conceptual label for registry item keys used in composition and reporting, not a separate wire-format object.              |

## Export Audit

- The source of truth for package facades lives in `polisyos.ir.api`; the table
  counts enumerate all six maps.
- `tests/unit/ir/test_public_surface.py` verifies that the table counts match
  the export manifest, package `__all__` values match that manifest, and the
  facades retain their lazy-import behavior. These are documentation/manifest
  consistency and import-mechanics checks, not proof of runtime semantics or
  authority/admissibility.

- `polisyos.ir.analytics` is intentionally curated: if a symbol is not listed in
  its package facade, import it from the specific analytics submodule instead.

- The analytics/world counts now also include supported interoperability bridge
  exports (causal ecosystem exchange and PROV-O mapping).

- The analytics facade now includes the supported spatial interference / MAUP
  contract family used by phase-2 aggregation-invariance diagnostics.

- The analytics facade also includes the Phase 2 network-generative block-bridge
  contracts used to carry SBM design strata into causal estimation.

- The analytics facade also includes the Phase 3 welfare/GE uncertainty bundle
  contracts used by welfare propagation and decision-packet aggregation.

- The analytics facade also includes the Phase 4 regime-shift forecast bundle
  contract used to gate long-horizon forecasts under structural breaks.

- The analytics facade also includes the Phase 4 exact ABM, microsim validation,
  temporal graph, space-time causal, and welfare multiplicity closure contracts.

- The analytics facade also includes the Phase 5 shift-diagnostic contract,
  operating-characteristic library, and readiness-impact surfaces consumed by
  `PredictionResult` workflows.

- The analytics facade also includes the Phase 5 dependent-copula sensitivity
  bundle/result contracts used for correlated-input sensitivity analysis.

- Validation hooks: `tests/unit/ir/test_public_surface.py` for IR package facades and
  the public-surface renderer in `polisyos-tools architecture guardrails` for the
  generated repository inventory.
