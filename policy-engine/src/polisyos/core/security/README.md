# Security (`polisyos.core.security`)

`core.security` is the shared zero-trust, multi-tenant runtime layer for PolicyOS. It covers cell
routing, identity/authz, delegation, chained audit, TEE, SBOM, SLSA, and quota enforcement.

## Role in System

- **Depends on:** `core.cache` for fast local memoization and shared runtime settings.
- **Used by:** `runtime/http`, audit export tooling, and any execution path that needs tenant isolation or attestation.
- **Boundary function:** keeps security primitives centralized so each product layer does not reimplement them.

## Key Concepts

- **Tenant and cell routing** - `cell.py`, `router.py`, and `tenant_context.py` keep requests scoped correctly.
- **Identity and authz** - `identity.py`, `access_scope.py`, `delegation.py`, and `authz.py` model request trust and authorization.
- **Audit chain** - chained logs, sinks, and verifiers provide tamper-evident records.
- **Chronology full-prefix verification** - `full_prefix.py` incrementally recomputes the exact
  domain-separated native prefix. It has only `verified`/`rejected` outcomes and cannot infer
  acceptance, currentness, completeness, or a native authority head.
- **Chronology anchor verification** - `chronology_anchor.py` verifies exact signed appointment,
  acceptance, retention, challenge, and readback bytes. `anchor_lineage.py` compare-and-appends
  owner heads without time-ordering incomparable branches. Neither module appoints an owner or
  holder, and the generic audit cold tier is not treated as custody evidence. The public helpers
  `verify_signed_evidence`, `verify_acceptance_appointment` and `verify_holder_appointment` reuse
  these exact checks for deployment composition; they never appoint their inputs.
- **TEE and attestation** - `tee.py` and `tee_middleware.py` gate sensitive execution paths.
- **SBOM and SLSA** - supply-chain checks and attestation clients enforce release discipline.
- **Quota enforcement** - `quota_registry.py` and `quota_enforcer.py` keep tenant/resource usage bounded.

## Public API

- routing/tenant: `CellRegistry`, `resolve_routing`, `tenant_scope`
- Local write transactions use `bind_action_commit` to propagate the owner's check,
  `action_commit_bound` to identify participating contexts and `hold_action_commit`
  to revalidate current evidence through publication. The check grants no role on its own.
- identity/authz: `AccessScope`, `OPAClient`
- delegation: delegation token helpers in `delegation.py`
- audit: audit sink/verifier helpers in `audit_sink.py` and `audit_verifier.py`
- quota: `TenantQuotaRegistry`, `TenantQuotaLimits`, `QuotaEnforcer`, `QuotaExceededError`, and `QuotaAccountingError` are available through the lazy security facade as identity-preserving aliases to their defining modules. `TenantQuotaRegistry.get_enforcer` returns that same `QuotaEnforcer` type; the facade does not change quota enforcement or accounting behavior.
- chronology: `FullPrefixVerifier` and `build_full_prefix_bundle` are exposed by both
  `polisyos.core` and `polisyos.core.security` facades. The public-surface contract lists both
  as supported entrypoints; its generated inventory still reports unresolved exports, so it
  does not establish per-symbol stability. Anchor codecs and exact receipt verifiers are
  available through `polisyos.core.security`, while the internal custody service is not public
- attestation: TEE and SBOM/SLSA helpers in `tee.py`, `sbom.py`, and `slsa/`

## Current State

- Last updated: 2026-10-19
- The package tree now includes `namespace.py`, `quota_enforcer.py`, and `quota_registry.py` alongside the existing zero-trust primitives.
- `runtime/http` remains the main consumer of the security middleware chain.
