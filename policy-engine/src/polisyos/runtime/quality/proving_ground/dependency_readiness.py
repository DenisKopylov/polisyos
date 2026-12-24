"""Resolve usable Layer 3 dependency evidence at its existing owner boundary."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from polisyos.runtime.quality.proving_ground.pinned_route_demand_home import (
    Layer3GXDataHomeBlockedError,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

DependencyStatus = Literal["pass", "fail", "missing"]

_POLICY_DESIGN_CASE_DIR = Path("architecture/policy_design_case")
G0_READINESS_PATH = _POLICY_DESIGN_CASE_DIR / "layer3_g0_readiness_manifest.json"
G1_READINESS_PATH = _POLICY_DESIGN_CASE_DIR / "layer3_g1_readiness_manifest.json"
G1_SOURCE_CONTRACTS_PATH = _POLICY_DESIGN_CASE_DIR / "layer3_g1_grounded_source_contracts.json"
G2_PASS_FIELDS = (
    "status",
    "g1_dependency_status",
    "g2_conformance_status",
    "g2_w12d_consumer_gate_status",
)
G3_PASS_FIELDS = (
    "g0_dependency_status",
    "g1_dependency_status",
    "g2_dependency_status",
    "g3_conformance_status",
    "g3_w12d_consumer_gate_status",
)
GL_PASS_FIELDS = ("g0_dependency_status", "gl_conformance_status")
G4_PASS_FIELDS = (
    "status",
    "g0_dependency_status",
    "g1_dependency_status",
    "g4_dependency_readiness_status",
    "g4_g5_promotion_handoff_status",
)
_G1_FRESHNESS_PATH = _POLICY_DESIGN_CASE_DIR / "layer3_g1_search_recall_freshness.json"
G1_DEPENDENCY_PATHS = (
    G1_READINESS_PATH,
    G1_SOURCE_CONTRACTS_PATH,
    _G1_FRESHNESS_PATH,
    _POLICY_DESIGN_CASE_DIR / "layer3_g1_adapter_contract_registry.toml",
    _POLICY_DESIGN_CASE_DIR / "layer3_g1_coverage_lineage_abstention_surface.json",
)


def read_dependency_manifest(path: Path) -> dict[str, Any] | None:
    """Read one selected report, distinguishing a missing file from a malformed report."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def declared_dependency_status(
    payload: Mapping[str, Any] | None, *, required_pass_fields: Sequence[str]
) -> DependencyStatus:
    """Resolve all required declaration axes without supplying source verification."""
    if payload is None or payload.get("status") == "missing":
        return "missing"
    return (
        "pass"
        if required_pass_fields
        and all(payload.get(field) == "pass" for field in required_pass_fields)
        else "fail"
    )


def limit_dependency_status(
    status: DependencyStatus, *upstream: DependencyStatus
) -> DependencyStatus:
    """Propagate a prerequisite refusal without claiming a missing report is present."""
    return "fail" if status == "pass" and any(item != "pass" for item in upstream) else status


def check_g0_dependency(repo_root: Path) -> DependencyStatus:
    """Resolve substrate readiness through the same G0 evidence gate that G1 uses."""
    import duckdb

    from polisyos.runtime.quality.proving_ground import substrate_grounding_search as g1

    if not (repo_root / G0_READINESS_PATH).is_file():
        return "missing"
    try:
        return "pass" if g1.build_g0_dependency_gate(repo_root)["status"] == "pass" else "fail"
    except (OSError, ValueError, Layer3GXDataHomeBlockedError, duckdb.Error):
        return "fail"


def check_g1_grounding_dependency(repo_root: Path) -> tuple[DependencyStatus, str]:
    """Verify that the current pinned G1 case supplies usable source grounding.

    A valid refusal, an abstention, and a healthy search can all conform to G1's
    engineering checks without yielding a source for downstream use. Replay
    the G1 owner only when the published case claims grounded evidence.
    """
    import duckdb

    from polisyos.runtime.quality.proving_ground import substrate_grounding_search as g1

    manifest = read_dependency_manifest(repo_root / G1_READINESS_PATH)
    if manifest is None:
        return "missing", "G1 readiness manifest is missing."
    if (manifest.get("schema_version"), manifest.get("rule_version")) != (
        g1.LAYER3_G1_SCHEMA_VERSION,
        g1.LAYER3_G1_RULE_VERSION,
    ):
        return "fail", "G1 readiness manifest schema or rule version is invalid."

    counts = manifest.get("counts")
    if (
        manifest.get("grounding_closure_outcome") != "grounded_or_uncertain"
        or not isinstance(counts, dict)
        or counts.get("grounding_closure_outcome") != "grounded_or_uncertain"
        or counts.get("g0_v2_dependency_status") != "pass"
        or counts.get("g1_l1_l5_l6_index_coverage_status") != "pass"
        or counts.get("g1_search_recall_status") != "pass"
        or counts.get("g1_index_freshness_status") != "pass"
        or counts.get("g1_search_engineering_quality_status") != "pass"
        or counts.get("selected_source_contract_v2_spike_status") != "valid_source_contract"
    ):
        return "fail", "G1 has no current grounded closure for the pinned source requirement."

    source_record = read_dependency_manifest(repo_root / G1_SOURCE_CONTRACTS_PATH)
    if source_record is None or any(
        not (repo_root / path).is_file() for path in G1_DEPENDENCY_PATHS
    ):
        return "missing", "A required G1 grounding dependency artifact is missing."
    source_payload = source_record.get("grounded_source_contracts")
    if (
        source_record.get("schema_version") != g1.LAYER3_G1_SCHEMA_VERSION
        or source_record.get("rule_version") != g1.LAYER3_G1_RULE_VERSION
        or not isinstance(source_payload, dict)
    ):
        return "fail", "G1 grounded source records have an invalid schema or rule version."
    bindings = source_payload.get("bindings")
    if not isinstance(bindings, list) or not bindings:
        return "fail", "G1 grounded source records contain no materialized binding."

    freshness_record = read_dependency_manifest(repo_root / _G1_FRESHNESS_PATH)
    if (
        freshness_record is None
        or freshness_record.get("schema_version") != g1.LAYER3_G1_SCHEMA_VERSION
        or freshness_record.get("rule_version") != g1.LAYER3_G1_RULE_VERSION
    ):
        return "fail", "G1 search freshness has an invalid schema or rule version."

    # Keep the downstream read bounded to the pinned requests, live source
    # contracts, and the known recall seed. No G1 bundle or generators run here.
    if check_g0_dependency(repo_root) != "pass":
        return "fail", "G1-reported readiness lost its G0 source-contract prerequisite."
    try:
        requests = g1._default_requests(repo_root)
        results = g1.build_substrate_grounding_search_adapter(repo_root, requests)
        ledgers = tuple(ledger for result in results for ledger in result.search_ledgers)
        live_source_contracts = g1._source_contract_records(results)
        recall = g1.validate_g1_search_recall_freshness(repo_root, ledgers)
        closure = g1.evaluate_g1_closure(
            search_results=results, source_contracts=live_source_contracts, recall=recall
        )
        effect = g1._selected_groundability_construct_ref(repo_root)
    except (OSError, TypeError, ValueError, Layer3GXDataHomeBlockedError, duckdb.Error):
        return "fail", "The current G1 owner inputs could not be replayed."

    if (
        closure != "grounded_or_uncertain"
        or live_source_contracts != source_payload
        or recall.model_dump(mode="json") != freshness_record.get("search_recall_freshness")
    ):
        return "fail", "Published G1 grounding differs from the current verified owner replay."
    if not any(
        result.binding is not None
        and result.binding.case_id == manifest.get("pinned_case_id")
        and result.binding.construct_bundle_id == manifest.get("pinned_construct_bundle_id")
        and result.binding.construct_ref == effect
        for result in results
    ):
        return "fail", "G1 has no verified binding for the pinned effect construct."
    return "pass", "The selected G1 source binding was reproduced from its owner inputs."
