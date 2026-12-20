"""Policy constants for documentation lifecycle validation."""

from __future__ import annotations

AUTHORING_SECTIONS = (
    "## Purpose",
    "## Allowed File Categories",
    "## Public/Private Boundary",
    "## Naming Convention",
    "## Test Location",
    "## Fixture/Data Policy",
    "## Generated File Policy",
    "## Extension Points",
    "## Deprecation And Shim Policy",
)

HIGH_VOLUME_SUBTREE_DOCS: dict[str, tuple[str, ...]] = {
    "docs/adr": ("README.md", "AUTHORING.md", "index.md", "by-topic.md", "index.toml"),
    "docs/archive/reports": ("README.md", "AUTHORING.md", "index.md"),
    "schemas/snapshots/ir": ("README.md", "AUTHORING.md", "index.md"),
    "src/polisyos/foundry/methods/catalog/causal": (
        "README.md",
        "AUTHORING.md",
        "index.md",
    ),
    "src/polisyos/ir/analytics": ("README.md", "AUTHORING.md", "index.md"),
    "src/polisyos/foundry/methods": ("README.md", "AUTHORING.md", "index.md"),
    "src/polisyos/data_forge/domains/legal/batch": (
        "README.md",
        "AUTHORING.md",
        "index.md",
    ),
    "src/polisyos/data_forge/domains/catalog/batch": ("README.md", "AUTHORING.md"),
    "src/polisyos/scientist/agent": ("README.md", "AUTHORING.md", "index.md"),
    "src/polisyos/scientist/methods/search": ("README.md", "AUTHORING.md", "index.md"),
    "src/polisyos/scientist/orchestration/engine": (
        "README.md",
        "AUTHORING.md",
        "index.md",
    ),
    "src/polisyos/runtime/http/services": ("README.md", "AUTHORING.md"),
    "src/polisyos/fabric/connectors/sources": ("README.md", "AUTHORING.md"),
    "apps/runtime-dashboard/src/shared/ui": ("README.md", "AUTHORING.md", "index.md"),
    "apps/runtime-dashboard/src/api": ("README.md", "AUTHORING.md", "index.md"),
    "apps/runtime-dashboard/src/features": ("README.md", "AUTHORING.md", "index.md"),
    "apps/runtime-dashboard/src/test": ("README.md", "AUTHORING.md"),
    "tests/unit/foundry/methods/catalog/causal": (
        "README.md",
        "AUTHORING.md",
        "index.md",
    ),
    "tests/unit/core/security": ("README.md", "AUTHORING.md"),
    "tests/unit/data_forge": ("README.md", "AUTHORING.md", "index.md"),
    "tests/unit/data_forge/domains/academic/batch": ("README.md", "AUTHORING.md"),
    "tests/unit/data_forge/legal_batch": ("README.md", "AUTHORING.md"),
    "tests/unit/foundry/agent_sim": ("README.md", "AUTHORING.md"),
    "tests/unit/foundry/methods": ("README.md", "AUTHORING.md"),
    "tests/unit/ir/analytics": ("README.md", "AUTHORING.md"),
    "tests/unit/runtime/http": ("README.md", "AUTHORING.md"),
    "tests/unit/scientist/agent": ("README.md", "AUTHORING.md"),
    "tests/unit/scientist/governance": ("README.md", "AUTHORING.md"),
    "tests/unit/scientist/orchestration/engine": ("README.md", "AUTHORING.md"),
    "tests/unit/scientist/search": ("README.md", "AUTHORING.md"),
    "tests/unit/scientist/nodes": ("README.md", "AUTHORING.md", "index.md"),
    "tests/_data": ("README.md", "AUTHORING.md", "index.md"),
    "tests/_golden": ("README.md", "AUTHORING.md"),
    "tests/_helpers": ("README.md", "AUTHORING.md"),
}

NAV_REQUIRED_TOKENS = (
    "ADR Index: adr/index.md",
    "ADRs By Topic: adr/by-topic.md",
    "Authoring Contract: adr/AUTHORING.md",
)
POLICY_DESIGN_CASE_SECOND_PACK_ADRS = {
    "0162": "docs/adr/0162-human-oversight-publication-external-audit-authority.md",
    "0163": "docs/adr/0163-lifecycle-ddm-ex-post-calibration.md",
    "0164": "docs/adr/0164-run-cost-proportionality-evidence-budget-governance.md",
    "0165": "docs/adr/0165-formal-policy-case-substrate-invariant-specs.md",
}
POLICY_DESIGN_CASE_SECOND_PACK_SURFACES = (
    "docs/system-design-decisions/policy-design-best-in-class-operating-model.md",
    "docs/plans/archive/2026-05-19-policyos-policy-design-case-implementation-plan.md",
    "docs/system-design-decisions/policy-design-case-decision-log.md",
)
POLICY_DESIGN_CASE_WAVE26_PLAN_CHECKBOXES = (
    "- [x] Second ADR pack is accepted and indexed.",
    "- [x] Later governance work has explicit ADR authority.",
)
KNOWN_REDIRECT_STUBS = ("frontend",)
REDIRECT_REQUIRED_FIELDS = (
    "owner",
    "target_path",
    "reason",
    "created_date",
    "sunset_date",
    "removal_gate",
)
REDIRECT_COMPATIBILITY_ADR_FIELD = "compatibility_adr"
REDIRECT_MAX_LIFETIME_DAYS = 90
REMOVED_REDIRECT_STUBS = {
    "/".join(("tests", "architecture")): "/".join(("tests", "repo_quality", "architecture")),
}
STALE_DIRECT_REFERENCE_TARGETS = {
    **REMOVED_REDIRECT_STUBS,
    "/".join(("frontend", "runtime-dashboard")): "/".join(("apps", "runtime-dashboard")),
    "/".join(("frontend", "runtime-api-client")): "/".join(("packages", "runtime-api-client")),
}
REFERENCE_SCAN_EXCLUDED_DIRS = frozenset(
    (
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        ".polisyos",
        "_build",
        "_cache",
        "__pycache__",
        "node_modules",
        "production_data",
        "runs",
    )
)
REFERENCE_SCAN_EXCLUDED_FILENAMES = frozenset(("package-lock.json", "pnpm-lock.yaml"))
GENERATED_PLAN_AGGREGATES = {
    "LEDGER.md": "tools/quality/validation/check_debt_ledger.py",
}
