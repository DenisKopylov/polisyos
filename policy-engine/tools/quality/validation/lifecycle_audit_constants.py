"""Shared lifecycle audit constants."""

from __future__ import annotations

from pathlib import Path

DEFAULT_AUDIT = (
    Path(__file__).resolve().parents[3]
    / "architecture"
    / "policy_design_case"
    / "layer3_gy_task0_audit"
    / "layer3_gy_generated_public_lifecycle_audit.json"
)

REQUIRED_PATTERNS = {
    "P01",
    "P03",
    "P05",
    "P07",
    "P10",
    "P13",
    "P15",
    "P25",
    "P29",
    "P31",
    "P32",
    "P33",
}
REQUIRED_NEGATIVES = {
    "do_not_count_projection_refs_as_api_dashboard_enforcement",
    "unregistered_gy_artifact_probe_fails_class_gate",
    "missing_registered_gy_output_fails_class_gate",
    "duplicate_gy_family_claim_fails_class_gate",
}
REQUIRED_ROWS = {
    "layer3_g1_to_g8_and_gl",
    "layer3_gx_hardening",
    "layer3_gy_task0_audit_artifacts",
    "runtime_openapi_snapshot",
    "runtime_api_client",
    "runtime_dashboard_api_types",
    "public_surface_inventory",
    "policy_design_case_inventory",
}
REQUIRED_SURFACES = {
    "policy_design_case_generated_audit_surfaces_section",
    "layer3_public_export_projection_refs",
    "runtime_api_dashboard_public_export_routes",
}
REQUIRED_ACCEPTANCE_PHRASES = {
    "producer write-closure",
    "deny-by-default output-root accounting",
    "exactly one generated-artifacts family",
    "missing registered outputs",
    "duplicate family claims",
    "stale_output_behavior",
    "unregistered GY output-root artifacts",
    "may_not_use_for/candidate_only/not_publishable",
}
GY_LIFECYCLE_ALLOWED_CLASSIFICATIONS = {
    "generated_committed",
    "source_committed",
    "surface_out_of_scope",
}
# Only bounds files considered for marker parsing; output-root accounting has no suffix filter.
GY_MARKER_CANDIDATE_EXTENSIONS = {
    ".blob",
    ".json",
    ".jsonl",
    ".md",
    ".toml",
}
GY_SCHEMA_PREFIXES = (
    "policyos.policy_design_case.layer3_gy",
    "layer3_gy",
)
FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE = (
    "policyos",
    "policy_design_case",
)
FAMILY_LIFECYCLE_SCHEMA_PREFIX_LAYER3_FLOOR = "layer3_g"
FAMILY_LIFECYCLE_SCHEMA_PREFIX_MIN_SEGMENTS = 3
GY_LIFECYCLE_MARKER_KEY = "gy_lifecycle_marker"
ScanExclusions = tuple[set[str], set[str]]
