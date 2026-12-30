"""Isolated owner-validator bridge for governed HTTP projections.

This module is executed as a child process. The runtime HTTP process never imports
the heavy artifact owners or their validators.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from polisyos.runtime.http.services.governed_projection_dependencies import (
    DependencyTracker,
    signed_dependency_manifest_matches,
)

if TYPE_CHECKING:
    from tools.quality.validation.artifact_lifecycle_manifest import N13bLifecycleManifest

_SCHEMA_VERSION = "policyos.runtime.governed_projection.owner_validation.v2"
_SHA256_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")

_DEPTH_PATH = "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json"
_VALUE_PATH = "architecture/policy_design_case/layer3_gy_value_gate_contract.json"
_DISPOSITION_PATH = (
    "architecture/policy_design_case/layer3_gy_generation_cycle_disposition_ledger.json"
)
_ENGINE_PATH = "architecture/policy_design_case/layer3_gy_task0_audit/layer3_gy_engine_census.json"
_FORK_B_PATH = "architecture/policy_design_case/layer3_gy_n10_cg1_l2_relation_census.json"
_ACQUISITION_PATH = "architecture/policy_design_case/layer3_gy_acquisition_contract.json"
_N13A_CENSUS_PATH = "architecture/policy_design_case/layer3_gy_n13a_acquisition_census.json"
_N13A_JOURNAL_PATH = "architecture/policy_design_case/layer3_gy_n13a_live_probe_journal.json"
_N13A_CATALOG_PATH = (
    "production_data/datasets_full_phase3full_20260327_183054/dataset_catalog.duckdb"
)
_N13A_PROJECTIONS = frozenset({"n13a-acquisition-census", "n13a-live-probe-journal"})
_ACQUISITION_GROWTH_V2_SCHEMA = "policyos.runtime.acquisition_growth_projection.v2"
_N13A_SUBSTRATE_PATH = (
    "architecture/policy_design_case/layer3_gy_intervention_substrate_contract.json"
)
_CAPABILITY_PATH = "architecture/policy_design_case/capability_reality_report.json"
_CLUSTER_PATH = "architecture/policy_design_case/cluster_ownership_map.toml"
_HEALTH_PATH = "architecture/policy_design_case/layer3_health_metric_ledgers.toml"
_CONFIDENCE_LEDGER_PATH = (
    "architecture/policy_design_case/layer3_gy_confidence_ledger_contract.json"
)
_VALUE_DEPENDENCY_DISCRIMINANT_PATH = (
    "architecture/policy_design_case/layer3_gy_n8_dependency_discriminant.json"
)

_VALIDATOR_METADATA: dict[str, tuple[str, str]] = {
    "depth-n-cycle-board": (
        "tools.quality.validation.check_layer3_gy_depth_n_universality_contract",
        "policyos.policy_design_case.gy_n10.depth_n_universality.v1",
    ),
    "value-gate": (
        "tools.quality.validation.check_layer3_gy_value_gate_contract:validate_payload",
        "policyos.policy_design_case.layer3_gy.value_gate_contract.v2",
    ),
    "generation-cycle-disposition": (
        "tools.quality.validation.check_layer3_gy_generation_cycle_disposition_ledger:validate_ledger",
        "policyos.policy_design_case.layer3_gy.generation_cycle_disposition_ledger.v1",
    ),
    "engine-census": (
        "tools.quality.validation.check_layer3_gy_engine_census:validate",
        "policyos.policy_design_case.layer3_gy_engine_census.v1",
    ),
    "fork-b-relation-census": (
        "tools.quality.validation.check_layer3_gy_n10_cg1_l2_relation_census:_validate",
        "policyos.gy_n10.cg1_l2_prior_census.compact.v1",
    ),
    "acquisition-routing-contract": (
        "tools.quality.validation.check_layer3_gy_acquisition_contract:validate_payload",
        "policyos.policy_design_case.layer3_gy.acquisition_contract.v1",
    ),
    "n13a-acquisition-census": (
        "tools.quality.validation.check_layer3_gy_n13a_acquisition_census:main",
        "policyos.layer3.gy.n13a.acquisition_census.v1",
    ),
    "n13a-live-probe-journal": (
        "tools.quality.validation.check_layer3_gy_n13a_acquisition_census:main",
        "policyos.layer3.gy.n13a.acquisition_census.v1",
    ),
    "acquisition-growth": (
        "polisyos.runtime.http.services."
        "governed_projection_validation_worker:validate_acquisition_growth",
        "policyos.runtime.acquisition_growth_projection.v1",
    ),
    "capability-reality": (
        "tools.quality.validation.check_policy_design_case_capability_ratchet:validate_capability_reality_report",
        "policyos.runtime.policy_design_case.capability_ratchet.v1",
    ),
    "cluster-ownership": (
        "tools.quality.validation.check_policy_design_case_cluster_ownership_map:validate_cluster_ownership_map",
        "policyos.policy_design_case.cluster_ownership_map.v1",
    ),
    "layer3-health-metrics": (
        "polisyos.runtime.quality.proving_ground.pre_adapter_grounding_inventory:HealthMetricLedger",
        "policyos.policy_design_case.layer3_g0_discovery_search.v2",
    ),
    "legacy-proving-ground": (
        "polisyos.corpus:load_universal_corpus_fixtures",
        "policyos.universal_corpus_manifest.v1",
    ),
    "surface-readiness": (
        "unregistered:surface-readiness-owner-validator",
        "unregistered",
    ),
    "confidence-ledger-risk-spend": (
        "tools.quality.validation.check_layer3_gy_confidence_ledger:validate_payload",
        "policyos.policy_design_case.layer3_gy.n11_confidence_ledger.v1",
    ),
}


def _sha256(raw: bytes) -> str:
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _aggregate_identity(bindings: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        dict(sorted(bindings.items())),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return _sha256(canonical)


def _safe_relative_path(value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("component_path_invalid")
    return path


def _verify_components(root: Path, bindings: Mapping[str, str]) -> list[str]:
    issues: list[str] = []
    for relative_path, expected_hash in sorted(bindings.items()):
        try:
            path = _safe_relative_path(relative_path)
        except ValueError:
            issues.append("component_path_invalid")
            continue
        if _SHA256_PATTERN.fullmatch(expected_hash) is None:
            issues.append("component_hash_format_invalid")
            continue
        try:
            actual_hash = _sha256((root / path).read_bytes())
        except OSError:
            issues.append("component_missing")
            continue
        if actual_hash != expected_hash:
            issues.append("component_hash_mismatch")
    return sorted(set(issues))


def _load_json(root: Path, relative_path: str) -> dict[str, Any]:
    value = json.loads((root / relative_path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("source_top_level_not_object")
    return value


def _load_toml(root: Path, relative_path: str) -> dict[str, Any]:
    value = tomllib.loads((root / relative_path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("source_top_level_not_object")
    return value


def _identity_issues(
    payload: Mapping[str, Any],
    *,
    schema_version: str,
    rule_version: str | None = None,
) -> list[str]:
    issues: list[str] = []
    if payload.get("schema_version") != schema_version:
        issues.append("schema_version_mismatch")
    if rule_version is not None and payload.get("rule_version") != rule_version:
        issues.append("rule_version_mismatch")
    return issues


def _extract_issue_codes(value: object) -> list[str]:
    if isinstance(value, Mapping):
        codes: list[str] = []
        for key, item in value.items():
            if key == "code" and isinstance(item, str) and item:
                codes.append(item)
            codes.extend(_extract_issue_codes(item))
        return codes
    if isinstance(value, Sequence) and not isinstance(
        value,
        (str, bytes, bytearray),
    ):
        return [code for item in value for code in _extract_issue_codes(item)]
    return []


def _missing_runtime_dependencies(*module_names: str) -> list[str]:
    missing: list[str] = []
    for name in module_names:
        try:
            available = importlib.util.find_spec(name) is not None
        except ModuleNotFoundError:
            available = False
        if not available:
            missing.append(f"owner_validator_dependency_missing_{name.replace('.', '_')}")
    return missing


def _validate_depth(root: Path) -> list[str]:
    payload = _load_json(root, _DEPTH_PATH)
    issues = _identity_issues(
        payload,
        schema_version="policyos.policy_design_case.gy_n10.depth_n_universality.v1",
        rule_version="policyos.layer3.gy.n10.depth_n_universality.v1",
    )
    issues.extend(_missing_runtime_dependencies("ortools.sat.python.cp_model"))
    if issues:
        return issues
    from tools.quality.validation.check_layer3_gy_depth_n_universality_contract import (
        composition_depth_binding_issues,
        validate_payload,
    )

    issues.extend(_extract_issue_codes(validate_payload(payload)))
    if not issues:
        issues.extend(_extract_issue_codes(composition_depth_binding_issues(root, payload)))
    return issues


def _validate_value(root: Path) -> list[str]:
    payload = _load_json(root, _VALUE_PATH)
    issues = _identity_issues(
        payload,
        schema_version="policyos.policy_design_case.layer3_gy.value_gate_contract.v2",
        rule_version="policyos.layer3.gy.n8.value_gate.v2",
    )
    issues.extend(_missing_runtime_dependencies("ortools.sat.python.cp_model"))
    if issues:
        return issues
    from tools.quality.validation.check_layer3_gy_value_gate_contract import validate_payload

    issues.extend(_extract_issue_codes(validate_payload(payload)))
    return issues


def _dependency_diagnostic_nonreceipt() -> dict[str, Any]:
    """Return the only result an unavailable ambient diagnostic may contribute."""

    return {
        "decision_role": "ambient_non_decisive",
        "predicate_class": None,
        "authority_boundary": None,
        "artifact_content_ref": None,
        "profile": None,
        "receipt_state": "not_received",
        "status": "not_established",
        "first_case": None,
    }


def _value_dependency_diagnostic(root: Path) -> dict[str, Any]:
    """Project N8's validated ambient diagnostic without reimplementing Foundry ownership."""

    from tools.quality.validation import check_layer3_gy_value_gate_contract as n8

    diagnostic = _dependency_diagnostic_nonreceipt()
    try:
        raw = (root / _VALUE_DEPENDENCY_DISCRIMINANT_PATH).read_bytes()
    except OSError:
        return diagnostic
    owner_result = n8.validate_foundry_dependency_discriminant(
        repo_root=root,
        companion=raw,
        diagnostic_verification=None,
    )
    if owner_result.content_ref is None or owner_result.profile_discriminant is None:
        return diagnostic
    try:
        companion = json.loads(raw)
        if not isinstance(companion, Mapping):
            return diagnostic
        profile = owner_result.profile_discriminant
        diagnostic.update(
            {
                "predicate_class": companion["predicate_class"],
                "authority_boundary": companion["authority_boundary"],
                "artifact_content_ref": owner_result.content_ref,
                "profile": profile.model_dump(mode="json"),
                "receipt_state": "received",
            }
        )
    except (KeyError, TypeError, ValueError):
        return {
            **diagnostic,
            "artifact_content_ref": None,
            "profile": None,
        }
    for finding in owner_result.ambient_findings:
        code = finding.get("code")
        if code == "dependency_environment_diagnostic_failed":
            diagnostic["status"] = "fail"
            value = finding.get("diagnostic")
            if isinstance(value, Mapping):
                first_case = value.get("first_case")
                diagnostic["first_case"] = (
                    dict(first_case) if isinstance(first_case, Mapping) else None
                )
            break
        if code in {
            "dependency_environment_diagnostic_not_established",
            "dependency_environment_diagnostic_not_received",
            "dependency_environment_diagnostic_not_reconciled",
        }:
            diagnostic["status"] = "not_established"
            break
    else:
        diagnostic["status"] = "pass"
    return diagnostic


def _validate_disposition(root: Path) -> list[str]:
    payload = _load_json(root, _DISPOSITION_PATH)
    issues = _identity_issues(
        payload,
        schema_version=(
            "policyos.policy_design_case.layer3_gy.generation_cycle_disposition_ledger.v1"
        ),
    )
    issues.extend(_missing_runtime_dependencies("ortools.sat.python.cp_model"))
    if issues:
        return issues
    from tools.quality.validation.check_layer3_gy_generation_cycle_disposition_ledger import (
        validate_ledger,
    )

    issues.extend(_extract_issue_codes(validate_ledger(root, payload)))
    return issues


def _validate_engine(root: Path) -> list[str]:
    payload = _load_json(root, _ENGINE_PATH)
    issues = _identity_issues(
        payload,
        schema_version="policyos.policy_design_case.layer3_gy_engine_census.v1",
        rule_version="policyos.layer3.gy.engine_reality_census.v1",
    )
    from tools.quality.validation.check_layer3_gy_engine_census import validate

    issues.extend(_extract_issue_codes(validate(payload)))
    return issues


def _validate_fork_b(root: Path) -> list[str]:
    payload = _load_json(root, _FORK_B_PATH)
    issues = _identity_issues(
        payload,
        schema_version="policyos.gy_n10.cg1_l2_prior_census.compact.v1",
        rule_version="policyos.layer3.gy.n10.cg1_relation_extension.v1",
    )
    from tools.quality.validation.check_layer3_gy_n10_cg1_l2_relation_census import (
        _validate,
    )

    _validate(payload)
    return issues


def _validate_acquisition(root: Path) -> list[str]:
    payload = _load_json(root, _ACQUISITION_PATH)
    issues = _identity_issues(
        payload,
        schema_version="policyos.policy_design_case.layer3_gy.acquisition_contract.v1",
    )
    issues.extend(_missing_runtime_dependencies("ortools.sat.python.cp_model"))
    if issues:
        return issues
    from tools.quality.validation.check_layer3_gy_acquisition_contract import validate_payload

    issues.extend(_extract_issue_codes(validate_payload(payload)))
    return issues


def _n13a_catalog_prerequisite(
    root: Path, catalog_run_profile: object
) -> tuple[Literal["failed", "not_run"], tuple[str, ...]] | None:
    """Check current Catalog planning prerequisites before reading the DB rows."""
    catalog = root / _N13A_CATALOG_PATH
    if catalog_run_profile is None:
        # A missing entry is observable from its parent without statting the DB.
        try:
            entries = os.listdir(catalog.parent)
        except (FileNotFoundError, NotADirectoryError):
            entries = []
        except OSError:
            return "failed", ("n13a_catalog_parent_unreadable",)
        if catalog.name not in entries:
            return "failed", ("owner_validator_dependency_missing_catalog",)
        return "not_run", ("catalog_run_profile_unresolved",)
    if not isinstance(catalog_run_profile, str):
        return "failed", ("catalog_run_profile_invalid",)

    from polisyos.data_forge.read_api.catalog import (
        CatalogSelectionError,
        current_catalog_publish_receipt,
        validate_catalog_run_profile,
    )

    try:
        profile = validate_catalog_run_profile(catalog_run_profile)
    except CatalogSelectionError as exc:
        return "failed", (exc.code,)
    if not catalog.is_file():
        return "failed", ("owner_validator_dependency_missing_catalog",)
    try:
        receipt = current_catalog_publish_receipt(catalog, run_profile=profile)
    except (OSError, ValueError):
        return "failed", ("n13a_catalog_publish_receipt_invalid",)
    if receipt.get("state") == "current":
        return None
    reason = str(receipt.get("reason") or "n13a_catalog_publish_receipt_reason_missing")
    if (
        receipt.get("state") != "not_established"
        or receipt.get("profile_input_coverage_state") == "malformed"
        or reason
        in {
            "producer_config_intent_unreconstructable",
            "graph_database_record_unreadable",
            "graph_database_record_unverified",
        }
    ):
        return "failed", (reason,)
    return "not_run", (reason,)


def _validate_n13a_canonical_recompute(root: Path) -> list[str]:
    catalog_path = root / _N13A_CATALOG_PATH
    if not catalog_path.is_file():
        return ["owner_validator_dependency_missing_catalog"]
    from tools.quality.validation import check_layer3_gy_n13a_acquisition_census

    output = io.StringIO()
    owner_root = check_layer3_gy_n13a_acquisition_census.POLICY_ENGINE_ROOT
    check_layer3_gy_n13a_acquisition_census.POLICY_ENGINE_ROOT = root
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            return_code = check_layer3_gy_n13a_acquisition_census.main(
                [
                    "--catalog-path",
                    str(catalog_path),
                    "--source-locator",
                    _N13A_CATALOG_PATH,
                    "--capstone-path",
                    str(root / _DEPTH_PATH),
                    "--intervention-substrate-path",
                    str(root / _N13A_SUBSTRATE_PATH),
                    "--value-gate-path",
                    str(root / _VALUE_PATH),
                    "--output",
                    str(root / _N13A_CENSUS_PATH),
                    "--probe-journal-path",
                    str(root / _N13A_JOURNAL_PATH),
                    "--check",
                ]
            )
    finally:
        check_layer3_gy_n13a_acquisition_census.POLICY_ENGINE_ROOT = owner_root
    if return_code == 0:
        return []
    for line in reversed(output.getvalue().splitlines()):
        try:
            report = json.loads(line)
        except json.JSONDecodeError:
            continue
        codes = _extract_issue_codes(report)
        if codes:
            return codes
    return ["n13a_canonical_recompute_failed"]


def _validate_n13a_census(root: Path) -> list[str]:
    return _validate_n13a_canonical_recompute(root)


def _validate_n13a_journal(root: Path) -> list[str]:
    return _validate_n13a_canonical_recompute(root)


def _n13b_owner_manifest(
    root: Path, *, ordinal: int, registry_bytes: bytes
) -> tuple[N13bLifecycleManifest, frozenset[str]]:
    """Derive the complete selected roster and its selected CAS file set."""
    from tools.quality.validation.layer3_gy_n13b_acquisition_contract import (
        DEFAULT_N13B_CAS,
        derive_lifecycle_manifest,
    )

    if ordinal == 1:
        return derive_lifecycle_manifest(root), frozenset()

    from tools.quality.validation.evidence_journal_custody import (
        derive_n13b_generated_registry_update,
    )
    from tools.quality.validation.metadata_lineage import metadata_lineage_path

    update = derive_n13b_generated_registry_update(root, metadata_lineage_ordinal=ordinal)
    if update.registry_bytes != registry_bytes:
        raise ValueError("acquisition_growth_generated_registry_drift")
    manifest = derive_lifecycle_manifest(
        root,
        metadata_lineage_ordinal=ordinal,
        required_cas_artifact_ids=update.required_cas_artifact_ids,
        required_cas_artifact_roots=update.required_cas_artifact_roots,
    )
    selected_root = metadata_lineage_path(DEFAULT_N13B_CAS, ordinal)
    prefix = selected_root.as_posix() + "/"
    selected_paths = frozenset(
        path for path in update.required_cas_output_paths if path.startswith(prefix)
    )
    if not selected_paths:
        raise ValueError("acquisition_growth_selected_cas_empty")
    return manifest, selected_paths


def validate_acquisition_growth(root: Path) -> list[str]:
    """Validate acquisition-growth inputs against the N13b owner denominator."""

    from polisyos.runtime.http.services.acquisition_surface_projection import (
        select_acquisition_evidence_edition,
    )
    from tools.quality.validation.derivation_consumer_replay import (
        DEFAULT_ACCEPTANCE_CONSUMER_REPLAY,
    )
    from tools.quality.validation.layer3_gy_n13b_acquisition_contract import N13bLifecycleManifest
    from tools.quality.validation.layer3_gy_n13b_derivation_universality import (
        DEFAULT_UNIVERSALITY_RECEIPT_V2,
    )

    try:
        registry_bytes = (root / "architecture/generated_artifacts.toml").read_bytes()
        edition = select_acquisition_evidence_edition(registry_bytes)
    except (OSError, ValueError):
        return ["acquisition_growth_registry_edition_invalid"]

    schemas = {
        "architecture/policy_design_case/layer3_gy_n13a_acquisition_census.json": (
            "policyos.policy_design_case.gy_n13a.acquisition_census.v1"
        ),
        "architecture/policy_design_case/layer3_gy_n13a_live_probe_journal.json": (
            "policyos.layer3.gy.n13a.live_probe_journal.v1"
        ),
        "architecture/policy_design_case/"
        "layer3_gy_n13a_worldbank_government_balance_carrier_liveness.json": (
            "policyos.layer3.gy.n13a.recurring_carrier_liveness.v1"
        ),
        edition.executor_path: ("policyos.layer3.gy.n13b.acquisition_executor_contract.v5"),
        edition.lifecycle_path: ("policyos.layer3.gy.n13b.lifecycle_manifest.v3"),
        edition.reentry_path: ("policyos.layer3.gy.n13b.reentry_trace.v1"),
    }
    if any(
        _load_json(root, path).get("schema_version") != schema for path, schema in schemas.items()
    ):
        return ["acquisition_growth_source_schema_mismatch"]
    lifecycle = _load_json(root, edition.lifecycle_path)
    registrations = lifecycle.get("registrations")
    if not isinstance(registrations, list):
        return ["acquisition_growth_lifecycle_denominator_mismatch"]
    active_receipt_paths = {DEFAULT_UNIVERSALITY_RECEIPT_V2.as_posix()}
    if edition.ordinal == 1:
        active_receipt_paths.add(DEFAULT_ACCEPTANCE_CONSUMER_REPLAY.as_posix())
    else:
        from tools.quality.validation.evidence_journal_custody import (
            n13b_generated_output_declared,
            n13b_universality_output,
        )
        from tools.quality.validation.layer3_gy_n13b_acquisition_contract import (
            DEFAULT_DERIVED_ACCEPTANCE,
        )
        from tools.quality.validation.layer3_gy_n13b_derivation_universality import (
            DEFAULT_UNIVERSALITY_RECEIPT,
        )
        from tools.quality.validation.metadata_lineage import metadata_lineage_path

        try:
            if n13b_universality_output(
                registry_bytes
            ) != DEFAULT_UNIVERSALITY_RECEIPT_V2 or n13b_generated_output_declared(
                registry_bytes, DEFAULT_ACCEPTANCE_CONSUMER_REPLAY
            ):
                return ["acquisition_growth_current_receipt_denominator_mismatch"]
        except (RuntimeError, ValueError):
            return ["acquisition_growth_current_receipt_denominator_mismatch"]
        active_receipt_paths.update(
            {
                DEFAULT_UNIVERSALITY_RECEIPT.as_posix(),
                metadata_lineage_path(DEFAULT_DERIVED_ACCEPTANCE, edition.ordinal).as_posix(),
                edition.reentry_path,
            }
        )
    try:
        owner_manifest, selected_cas_paths = _n13b_owner_manifest(
            root, ordinal=edition.ordinal, registry_bytes=registry_bytes
        )
    except (OSError, RuntimeError, ValueError):
        return ["acquisition_growth_owner_denominator_mismatch"]
    # Only the recomputed roster can attest an absent output. A contradictory
    # count in a stored manifest is a mismatch against that roster.
    if owner_manifest.phantom_output_count:
        return ["acquisition_growth_lifecycle_declared_output_missing"]
    receipt_contents: dict[str, bytes] = {}
    selected_cas_contents: dict[str, bytes] = {}
    for row in registrations:
        if not isinstance(row, Mapping):
            return ["acquisition_growth_lifecycle_content_binding_mismatch"]
        status = row.get("registration_status")
        if status == "writer_managed":
            if row.get("byte_sha256") is not None or row.get("byte_size") is not None:
                return ["acquisition_growth_lifecycle_content_binding_mismatch"]
            continue
        relative_path = row.get("path")
        expected_hash = row.get("byte_sha256")
        expected_size = row.get("byte_size")
        if (
            not isinstance(relative_path, str)
            or not isinstance(expected_hash, str)
            or _SHA256_PATTERN.fullmatch(expected_hash) is None
            or not isinstance(expected_size, int)
            or isinstance(expected_size, bool)
            or expected_size < 0
        ):
            return ["acquisition_growth_lifecycle_content_binding_mismatch"]
        try:
            raw = (root / _safe_relative_path(relative_path)).read_bytes()
        except (OSError, ValueError):
            return ["acquisition_growth_lifecycle_content_binding_mismatch"]
        if _sha256(raw) != expected_hash or len(raw) != expected_size:
            return ["acquisition_growth_lifecycle_content_binding_mismatch"]
        if relative_path in active_receipt_paths:
            receipt_contents[relative_path] = raw
        if relative_path in selected_cas_paths:
            selected_cas_contents[relative_path] = raw
    try:
        persisted_manifest = N13bLifecycleManifest.model_validate(lifecycle)
    except ValueError:
        return ["acquisition_growth_lifecycle_manifest_invalid"]
    if persisted_manifest != owner_manifest:
        return ["acquisition_growth_owner_denominator_mismatch"]
    if edition.ordinal > 1:
        if set(receipt_contents) != active_receipt_paths or (
            set(selected_cas_contents) != selected_cas_paths
        ):
            return ["acquisition_growth_current_receipt_denominator_mismatch"]
        return _validate_selected_n13b_attempt(
            root,
            ordinal=edition.ordinal,
            executor_path=edition.executor_path,
            reentry_path=edition.reentry_path,
            lifecycle=owner_manifest,
            receipt_contents=receipt_contents,
            cas_contents=selected_cas_contents,
        )
    selected_paths = {row.path for row in owner_manifest.registrations} & active_receipt_paths
    if selected_paths:
        if selected_paths != active_receipt_paths or receipt_contents.keys() != selected_paths:
            return ["acquisition_growth_current_receipt_denominator_mismatch"]
        return _validate_current_n13b_pair(root, owner_manifest, receipt_contents)
    return []


def _validate_current_n13b_pair(
    root: Path, lifecycle: N13bLifecycleManifest, receipt_contents: Mapping[str, bytes]
) -> list[str]:
    """Bind the selected contract, standalone lifecycle and both current receipts."""

    from polisyos.fabric.data_plane import canonical_json_bytes
    from tools.quality.validation.derivation_consumer_replay import (
        DEFAULT_ACCEPTANCE_CONSUMER_REPLAY,
        AcceptanceConsumerReplayReceipt,
    )
    from tools.quality.validation.layer3_gy_n13b_acquisition_contract import (
        DEFAULT_DERIVED_ACCEPTANCE,
        DEFAULT_N13B_CONTRACT,
        N13bAcquisitionExecutorContract,
    )
    from tools.quality.validation.layer3_gy_n13b_derivation_universality import (
        DEFAULT_UNIVERSALITY_RECEIPT,
        DEFAULT_UNIVERSALITY_RECEIPT_V2,
        DerivationUniversalityReceiptV2,
    )

    try:
        executor = N13bAcquisitionExecutorContract.model_validate_json(
            (root / DEFAULT_N13B_CONTRACT).read_bytes()
        )
    except (OSError, ValueError):
        return ["acquisition_growth_current_executor_invalid"]
    if executor.lifecycle != lifecycle:
        return ["acquisition_growth_current_pair_mismatch"]

    universality_path = DEFAULT_UNIVERSALITY_RECEIPT_V2.as_posix()
    replay_path = DEFAULT_ACCEPTANCE_CONSUMER_REPLAY.as_posix()
    try:
        universality = DerivationUniversalityReceiptV2.model_validate_json(
            receipt_contents[universality_path]
        )
        replay = AcceptanceConsumerReplayReceipt.model_validate_json(receipt_contents[replay_path])
    except ValueError:
        return ["acquisition_growth_current_receipt_invalid"]

    bindings = {row.path: row for row in executor.evidence_bindings}
    registered = {row.path: row for row in lifecycle.registrations}
    for path, receipt, previous_path in (
        (universality_path, universality, DEFAULT_UNIVERSALITY_RECEIPT.as_posix()),
        (replay_path, replay, DEFAULT_DERIVED_ACCEPTANCE.as_posix()),
    ):
        row = registered[path]
        binding = bindings.get(path)
        previous = registered.get(previous_path)
        predecessor = bindings.get(previous_path)
        if (
            row.role != "receipt"
            or binding is None
            or binding.file_sha256 != row.byte_sha256
            or binding.byte_size != row.byte_size
            or binding.schema_version != receipt.schema_version
            or binding.content_identity != receipt.receipt_sha256
            or previous is None
            or previous.byte_sha256 != receipt.predecessor_file_sha256
            or predecessor is None
            or predecessor.file_sha256 != previous.byte_sha256
            or predecessor.content_identity != receipt.predecessor_receipt_sha256
            or canonical_json_bytes(receipt.model_dump(mode="json")) != receipt_contents[path]
        ):
            return ["acquisition_growth_current_receipt_binding_mismatch"]
    if (
        universality.current_proof.catalog_sha256_before != executor.baseline_sha256
        or tuple(item.consumer_method_id for item in replay.consumers)
        != executor.derivation.consumer_method_ids
        or any(
            str(item.consumption.certificate_artifact_id)
            != executor.derivation.certificate_artifact_id
            or str(item.consumption.derived_artifact_id) != executor.derivation.derived_artifact_id
            for item in replay.consumers
        )
    ):
        return ["acquisition_growth_current_receipt_scope_mismatch"]
    return []


def _validate_selected_n13b_attempt(
    root: Path,
    *,
    ordinal: int,
    executor_path: str,
    reentry_path: str,
    lifecycle: N13bLifecycleManifest,
    receipt_contents: Mapping[str, bytes],
    cas_contents: Mapping[str, bytes],
) -> list[str]:
    """Reconcile a selected attempt against its persisted owners and consumers."""
    from tempfile import TemporaryDirectory

    from polisyos.fabric.data_plane import canonical_json_bytes
    from tools.quality.validation.layer3_gy_n13b_acceptance import AcceptanceCaseReceipt
    from tools.quality.validation.layer3_gy_n13b_acquisition_contract import (
        DEFAULT_DERIVED_ACCEPTANCE,
        DEFAULT_N13B_CAS,
        N13bAcquisitionExecutorContract,
        derive_derivation_projection,
        derive_derivation_universality_projection,
    )
    from tools.quality.validation.layer3_gy_n13b_derivation_universality import (
        DEFAULT_UNIVERSALITY_RECEIPT,
        DEFAULT_UNIVERSALITY_RECEIPT_V2,
        DerivationUniversalityReceipt,
        DerivationUniversalityReceiptV2,
    )
    from tools.quality.validation.layer3_gy_n13b_reentry import N13bReentryTrace
    from tools.quality.validation.metadata_lineage import metadata_lineage_path

    acceptance_path = metadata_lineage_path(DEFAULT_DERIVED_ACCEPTANCE, ordinal).as_posix()
    previous_path = DEFAULT_UNIVERSALITY_RECEIPT.as_posix()
    current_path = DEFAULT_UNIVERSALITY_RECEIPT_V2.as_posix()
    try:
        executor = N13bAcquisitionExecutorContract.model_validate_json(
            (root / _safe_relative_path(executor_path)).read_bytes()
        )
        acceptance = AcceptanceCaseReceipt.model_validate_json(receipt_contents[acceptance_path])
        reentry = N13bReentryTrace.model_validate_json(receipt_contents[reentry_path])
        previous = DerivationUniversalityReceipt.model_validate_json(
            receipt_contents[previous_path]
        )
        current = DerivationUniversalityReceiptV2.model_validate_json(
            receipt_contents[current_path]
        )
    except (KeyError, OSError, ValueError):
        return ["acquisition_growth_current_receipt_invalid"]
    if executor.lifecycle != lifecycle:
        return ["acquisition_growth_current_pair_mismatch"]

    bindings = {row.path: row for row in executor.evidence_bindings}
    registered = {row.path: row for row in lifecycle.registrations}
    for path, receipt, identity in (
        (acceptance_path, acceptance, acceptance.receipt_sha256),
        (reentry_path, reentry, reentry.trace_sha256),
        (previous_path, previous, previous.receipt_sha256),
        (current_path, current, current.receipt_sha256),
    ):
        row = registered.get(path)
        binding = bindings.get(path)
        raw = receipt_contents[path]
        if (
            row is None
            or row.role != "receipt"
            or row.registration_status != "content_bound"
            or binding is None
            or binding.file_sha256 != row.byte_sha256
            or binding.byte_size != row.byte_size
            or binding.schema_version != receipt.schema_version
            or binding.content_identity != identity
            or canonical_json_bytes(receipt.model_dump(mode="json")) != raw
        ):
            return ["acquisition_growth_current_receipt_binding_mismatch"]
    if (
        current.predecessor_path != previous_path
        or current.predecessor_file_sha256 != _sha256(receipt_contents[previous_path])
        or current.predecessor_receipt_sha256 != previous.receipt_sha256
        or current.current_proof.catalog_sha256_before != executor.baseline_sha256
        or acceptance.baseline_sha256 != executor.baseline_sha256
        or reentry.baseline_sha256 != executor.baseline_sha256
        or reentry.acceptance_case_receipt_sha256 != acceptance.receipt_sha256
        or executor.derivation_universality != derive_derivation_universality_projection(current)
    ):
        return ["acquisition_growth_current_receipt_scope_mismatch"]
    reentry_values = {
        "target_variable": reentry.target_variable,
        "trace_sha256": reentry.trace_sha256,
        "availability_count_before": reentry.availability_count_before,
        "availability_count_after": reentry.availability_count_after,
        "availability_count_delta": reentry.availability_count_delta,
        "overlay_epoch_count": reentry.overlay_state.epoch_count,
        "overlay_admitted_observation_count": reentry.overlay_state.admitted_observation_count,
        "fetch_plan_count": reentry.catalog_resolution.fetch_plan_count,
        "fetch_plan_execution_count": reentry.catalog_resolution.fetch_plan_execution_count,
        "reentry_disposition": reentry.reentry_disposition,
        "world_growth_status": reentry.world_growth_status,
        "world_growth_event_count": reentry.world_growth_event_count,
    }
    if executor.reentry.identity_payload() != reentry_values:
        return ["acquisition_growth_current_receipt_scope_mismatch"]

    # The retained CAS has no lock files. Reopen only its already verified
    # selected bytes in a disposable store so the real consumer owner can run
    # without creating locks or recovering stages inside historical evidence.
    selected_root = metadata_lineage_path(DEFAULT_N13B_CAS, ordinal)
    try:
        with TemporaryDirectory(prefix="policyos-n13b-replay-") as temporary:
            destination = Path(temporary) / "cas"
            destination.mkdir()
            for source, raw in sorted(cas_contents.items()):
                relative = _safe_relative_path(source).relative_to(selected_root)
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
            actual = derive_derivation_projection(acceptance=acceptance, cas_root=destination)
    except (OSError, RuntimeError, TypeError, ValueError):
        return ["acquisition_growth_current_consumer_replay_failed"]
    if actual != executor.derivation:
        return ["acquisition_growth_current_receipt_scope_mismatch"]
    return []


def _acquisition_growth_inputs(
    root: Path,
) -> tuple[set[str], dict[str, Any]]:
    n13a_paths = (
        "architecture/policy_design_case/layer3_gy_n13a_acquisition_census.json",
        "architecture/policy_design_case/layer3_gy_n13a_live_probe_journal.json",
        "architecture/policy_design_case/"
        "layer3_gy_n13a_worldbank_government_balance_carrier_liveness.json",
    )
    from polisyos.runtime.http.services.acquisition_surface_projection import (
        select_acquisition_evidence_edition,
    )

    registry_bytes = (root / "architecture/generated_artifacts.toml").read_bytes()
    edition = select_acquisition_evidence_edition(registry_bytes)
    lifecycle = _load_json(root, edition.lifecycle_path)
    owner_manifest, _ = _n13b_owner_manifest(
        root, ordinal=edition.ordinal, registry_bytes=registry_bytes
    )
    registered_paths = {row.path for row in owner_manifest.registrations}
    paths = {*n13a_paths, *registered_paths}
    inputs: dict[str, Any] = {
        "census": _load_json(root, n13a_paths[0]),
        "journal": _load_json(root, n13a_paths[1]),
        "carrier_liveness": _load_json(root, n13a_paths[2]),
        "executor_contract": _load_json(root, edition.executor_path),
        "lifecycle_manifest": lifecycle,
        "reentry_trace": _load_json(root, edition.reentry_path),
    }
    from polisyos.runtime.quality.non_data_acquisition import load_non_data_projection_source

    non_data = load_non_data_projection_source(governed_root=root, census=inputs["census"])
    paths.update(path for path, _ in non_data.component_bindings)
    inputs["non_data_routes"] = non_data.routes
    return paths, inputs


def _validate_acquisition_growth_projection(
    root: Path,
    *,
    bindings: Mapping[str, str],
    projection_payload: Mapping[str, Any],
) -> list[str]:
    expected_paths, inputs = _acquisition_growth_inputs(root)
    issues: list[str] = []
    if set(bindings) != expected_paths:
        issues.append("acquisition_growth_component_denominator_mismatch")
    if issues:
        return issues
    schema_version = projection_payload.get("schema_version")
    if schema_version == _ACQUISITION_GROWTH_V2_SCHEMA:
        issues.extend(_validate_n13a_canonical_recompute(root))
        if issues:
            return issues
        from polisyos.runtime.http.services.acquisition_surface_projection import (
            build_acquisition_growth_projection_v2,
        )

        expected = build_acquisition_growth_projection_v2(**inputs).model_dump(mode="json")
    else:
        from polisyos.runtime.http.services.acquisition_surface_projection import (
            build_acquisition_growth_projection,
        )

        expected = build_acquisition_growth_projection(**inputs).model_dump(mode="json")
    if expected != dict(projection_payload):
        issues.append("acquisition_growth_projection_recompute_mismatch")
    return issues


def _validate_capability(root: Path) -> list[str]:
    payload = _load_json(root, _CAPABILITY_PATH)
    from tools.quality.validation.check_policy_design_case_capability_ratchet import (
        validate_capability_reality_report,
    )

    result = validate_capability_reality_report(payload, repo_root=root)
    return _extract_issue_codes(result)


def _validate_cluster(root: Path) -> list[str]:
    payload = _load_toml(root, _CLUSTER_PATH)
    issues = _identity_issues(
        payload,
        schema_version="policyos.policy_design_case.cluster_ownership_map.v1",
    )
    from tools.quality.validation.check_policy_design_case_cluster_ownership_map import (
        validate_cluster_ownership_map,
    )

    issues.extend(_extract_issue_codes(validate_cluster_ownership_map(root)))
    return issues


def _validate_health(root: Path) -> list[str]:
    payload = _load_toml(root, _HEALTH_PATH)
    issues = _identity_issues(
        payload,
        schema_version="policyos.policy_design_case.layer3_g0_discovery_search.v2",
        rule_version="policyos.layer3.g0.discovery_search_free_growth.v2",
    )
    from polisyos.runtime.quality.proving_ground.pre_adapter_grounding_inventory import (
        HealthMetricLedger,
        _health_metric_ledgers,
    )

    rows = payload.get("health_metric_ledgers")
    if not isinstance(rows, list):
        return [*issues, "health_metric_ledgers_missing"]
    actual = tuple(HealthMetricLedger.model_validate(row) for row in rows)
    expected = tuple(_health_metric_ledgers())
    if actual != expected:
        issues.append("health_metric_ledgers_owner_drift")
    return issues


def _validate_proving_ground(root: Path) -> list[str]:
    """Defer the fixture denominator to the canonical source projector.

    ``GovernedProjectionService._project_proving_ground`` rejects a source whose
    identities or records do not contain exactly 13 rows before this worker can run.
    The worker still verifies every component binding before and after this callback
    and binds the already-projected payload into its semantic receipt.
    """

    del root
    return []


def _validate_confidence_ledger(
    root: Path,
    requested_projection: Mapping[str, Any],
) -> dict[str, Any]:
    """Run the real N11 validator and freeze source/request arithmetic facts."""

    from polisyos.runtime.quality.confidence_ledger import (
        ConfidenceLedgerSemanticReceiptProjection,
        load_confidence_ledger_registry,
    )
    from tools.quality.validation.check_layer3_gy_confidence_ledger import (
        validate_payload,
    )

    artifact = _load_json(root, _CONFIDENCE_LEDGER_PATH)
    issues = _extract_issue_codes(validate_payload(artifact))
    facts: dict[str, Any] = {
        "issue_codes": issues,
        "source_payload_equal": None,
        "registry_content_hash": None,
        "registry_projection_hash": None,
        "frozen_semantic_projection_hash": None,
        "recomputed_total_spend_numerator": None,
        "recomputed_total_spend_denominator": None,
        "registry_delta_numerator": None,
        "registry_delta_denominator": None,
    }
    try:
        semantic = ConfidenceLedgerSemanticReceiptProjection.model_validate_json(
            json.dumps(
                artifact.get("real_ledger_projection"),
                separators=(",", ":"),
                sort_keys=True,
            ),
            strict=True,
        )
        requested = ConfidenceLedgerSemanticReceiptProjection.model_validate_json(
            json.dumps(
                requested_projection,
                separators=(",", ":"),
                sort_keys=True,
            ),
            strict=True,
        )
    except (TypeError, ValueError):
        issues.append("confidence_semantic_projection_invalid")
        return facts
    facts["source_payload_equal"] = semantic.model_dump(mode="json") == requested.model_dump(
        mode="json"
    )
    if not facts["source_payload_equal"]:
        issues.append("source_projection_payload_mismatch")

    raw_registry_projection = artifact.get("registry_projection")
    if not isinstance(raw_registry_projection, Mapping):
        issues.append("confidence_registry_projection_invalid")
        return facts
    registry_fields = (
        "policy",
        "obligation_pools",
        "proof_profiles",
        "schedule_profiles",
        "instruments",
        "certificate_class_routes",
    )
    try:
        registry_payload = {field: raw_registry_projection[field] for field in registry_fields}
        registry_payload["schema_version"] = raw_registry_projection["registry_schema_version"]
        registry = load_confidence_ledger_registry(registry_payload)
        registry_content_hash = str(raw_registry_projection["registry_content_hash"])
        registry_projection_hash = str(raw_registry_projection["projection_hash"])
        if registry.content_hash != registry_content_hash:
            raise ValueError("confidence_registry_content_hash_mismatch")
    except (KeyError, TypeError, ValueError):
        issues.append("confidence_registry_projection_invalid")
        return facts

    recomputed_total = sum(
        (check.spend.fraction for check in semantic.checks),
        start=registry.policy.delta.fraction * 0,
    )
    facts.update(
        {
            "registry_content_hash": registry.content_hash,
            "registry_projection_hash": registry_projection_hash,
            "frozen_semantic_projection_hash": semantic.projection_hash,
            "recomputed_total_spend_numerator": recomputed_total.numerator,
            "recomputed_total_spend_denominator": recomputed_total.denominator,
            "registry_delta_numerator": registry.policy.delta.numerator,
            "registry_delta_denominator": registry.policy.delta.denominator,
        }
    )
    return facts


_VALIDATORS: dict[str, Callable[[Path], list[str]]] = {
    "depth-n-cycle-board": _validate_depth,
    "value-gate": _validate_value,
    "generation-cycle-disposition": _validate_disposition,
    "engine-census": _validate_engine,
    "fork-b-relation-census": _validate_fork_b,
    "acquisition-routing-contract": _validate_acquisition,
    "n13a-acquisition-census": _validate_n13a_census,
    "n13a-live-probe-journal": _validate_n13a_journal,
    "acquisition-growth": validate_acquisition_growth,
    "capability-reality": _validate_capability,
    "cluster-ownership": _validate_cluster,
    "layer3-health-metrics": _validate_health,
    "legacy-proving-ground": _validate_proving_ground,
}


def _semantic_projection_hash(
    projection_id: str,
    payload: Mapping[str, Any],
) -> tuple[str, str]:
    if projection_id == "confidence-ledger-risk-spend":
        from polisyos.runtime.quality.confidence_ledger import (
            ConfidenceLedgerSemanticReceiptProjection,
        )

        semantic = ConfidenceLedgerSemanticReceiptProjection.model_validate_json(
            json.dumps(payload, separators=(",", ":"), sort_keys=True),
            strict=True,
        )
        return (
            semantic.projection_hash,
            "policyos.runtime.confidence_ledger.semantic_projection.v1",
        )
    if projection_id in {"n13a-acquisition-census", "n13a-live-probe-journal"}:
        from tools.quality.validation.layer3_gy_n13a_acquisition_census import (
            semantic_content_hash,
        )

        return (
            semantic_content_hash(payload),
            "policyos.layer3.gy.n13a.acquisition_census.v1",
        )
    from polisyos.pdc import gy_content_hash

    return gy_content_hash(payload), "polisyos.pdc.gy_content_hash.v1"


def _validate_request(request: Mapping[str, Any]) -> dict[str, Any]:
    projection_id = str(request.get("projection_id") or "unknown")
    raw_root = request.get("repository_root")
    raw_bindings = request.get("component_bindings")
    raw_projection_payload = request.get("projection_payload")
    bindings = (
        {str(key): str(value) for key, value in raw_bindings.items()}
        if isinstance(raw_bindings, Mapping)
        else {}
    )
    projection_payload = (
        {str(key): value for key, value in raw_projection_payload.items()}
        if isinstance(raw_projection_payload, Mapping)
        else {}
    )
    validator_id, validator_version = _VALIDATOR_METADATA.get(
        projection_id,
        ("unregistered:unknown-projection", "unregistered"),
    )
    acquisition_growth_v2 = (
        projection_id == "acquisition-growth"
        and projection_payload.get("schema_version") == _ACQUISITION_GROWTH_V2_SCHEMA
    )
    if acquisition_growth_v2:
        validator_version = _ACQUISITION_GROWTH_V2_SCHEMA
    result = {
        "schema_version": _SCHEMA_VERSION,
        "projection_id": projection_id,
        "validator_id": validator_id,
        "validator_version": validator_version,
        "status": "failed",
        "bound_aggregate_identity": _aggregate_identity(bindings),
        "bound_source_identities": dict(sorted(bindings.items())),
        "bound_projection_payload_hash": _aggregate_identity(projection_payload),
        "semantic_projection_hash": None,
        "semantic_projection_hash_rule_version": None,
        "dependency_aggregate_identity": _aggregate_identity({}),
        "dependency_bindings": {},
        "issue_codes": [],
        "source_payload_equal": None,
        "registry_content_hash": None,
        "registry_projection_hash": None,
        "frozen_semantic_projection_hash": None,
        "recomputed_total_spend_numerator": None,
        "recomputed_total_spend_denominator": None,
        "registry_delta_numerator": None,
        "registry_delta_denominator": None,
    }
    if (
        not isinstance(raw_root, str)
        or not raw_root
        or not bindings
        or not isinstance(raw_projection_payload, Mapping)
    ):
        result["issue_codes"] = ["validation_request_invalid"]
        return result
    root = Path(raw_root).resolve()
    raw_installed = request.get("installed_depth_owner")
    tracker = DependencyTracker(root, ignore_transient=raw_installed is None)
    for relative_path in bindings:
        try:
            tracker.record(root / _safe_relative_path(relative_path))
        except ValueError:
            continue
    issues: list[str] = []
    semantic_projection_hash: str | None = None
    semantic_hash_rule: str | None = None
    prerequisite = None
    catalog_run_profile = request.get("catalog_run_profile")
    requires_n13a_owner_proof = projection_id in _N13A_PROJECTIONS or acquisition_growth_v2
    if requires_n13a_owner_proof:
        if isinstance(catalog_run_profile, str):
            result["bound_catalog_run_profile"] = catalog_run_profile
        if not _verify_components(root, bindings):
            # The tracker hashes every file it sees even when the owner only stats it.
            prerequisite = _n13a_catalog_prerequisite(root, catalog_run_profile)
    not_run = False
    after_issues: list[str] = []
    installed = None
    with contextlib.ExitStack() as scopes:
        if raw_installed is not None:
            if projection_id != "depth-n-cycle-board":
                issues.append("installed_owner_projection_unsupported")
            else:
                from polisyos.runtime.quality.installed_depth_owner import InstalledDepthOwnerInput
                from tools.quality.validation.universality_preflight import (
                    installed_universality_owner,
                )

                try:
                    inputs = InstalledDepthOwnerInput.model_validate(raw_installed)
                    raw_workspace = request.get("installed_owner_workspace")
                    if inputs.repository_root.resolve() != root:
                        issues.append("installed_owner_data_root_mismatch")
                    elif not isinstance(raw_workspace, str) or not raw_workspace:
                        issues.append("installed_owner_workspace_missing")
                    else:
                        installed = scopes.enter_context(
                            installed_universality_owner(
                                inputs,
                                worker_file=Path(__file__).resolve(),
                                workspace_root=Path(raw_workspace),
                            )
                        )
                        result["bound_installed_owner"] = dict(installed.identity)
                except (RuntimeError, ValueError, OSError) as exc:
                    code = getattr(exc, "code", None) or "installed_owner_inputs_invalid"
                    issues.append(str(code))
        scopes.enter_context(tracker)
        component_issues = _verify_components(root, bindings)
        issues.extend(component_issues)
        validator = _VALIDATORS.get(projection_id)
        confidence_ledger = projection_id == "confidence-ledger-risk-spend"
        if not issues and requires_n13a_owner_proof:
            # Eligible inputs re-read current producer evidence before entering the owner.
            if prerequisite is None:
                prerequisite = _n13a_catalog_prerequisite(root, catalog_run_profile)
            if prerequisite is not None:
                status, prerequisite_issues = prerequisite
                issues.extend(prerequisite_issues)
                not_run = status == "not_run"
        if not issues and validator is None and not confidence_ledger:
            issues.append("owner_validator_unregistered")
        if not issues and confidence_ledger:
            try:
                with (
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    facts = _validate_confidence_ledger(root, projection_payload)
                issues.extend(facts.pop("issue_codes"))
                result.update(facts)
            except SystemExit as exc:
                issues.append(f"owner_validator_system_exit_{exc.code}")
            except Exception as exc:  # isolate owner validator failures as data
                error_code = getattr(exc, "code", None)
                issues.append(str(error_code or type(exc).__name__))
        elif not issues and validator is not None:
            try:
                with (
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    issues.extend(validator(root))
                    if projection_id == "value-gate" and not issues:
                        try:
                            diagnostic = _value_dependency_diagnostic(root)
                        except Exception:
                            diagnostic = _dependency_diagnostic_nonreceipt()
                        result["related_dependency_diagnostic"] = diagnostic
                    if projection_id == "acquisition-growth" and not issues:
                        issues.extend(
                            _validate_acquisition_growth_projection(
                                root,
                                bindings=bindings,
                                projection_payload=projection_payload,
                            )
                        )
            except SystemExit as exc:
                issues.append(f"owner_validator_system_exit_{exc.code}")
            except Exception as exc:  # isolate owner validator failures as data
                error_code = getattr(exc, "code", None)
                issues.append(str(error_code or type(exc).__name__))
        if not component_issues:
            after_issues = _verify_components(root, bindings)
            if after_issues:
                issues.append("component_changed_during_validation")
                issues.extend(after_issues)
        if not issues:
            try:
                semantic_projection_hash, semantic_hash_rule = _semantic_projection_hash(
                    projection_id,
                    projection_payload,
                )
            except Exception as exc:  # hash owner failures are typed validation failures
                issues.append(f"semantic_projection_hash_{type(exc).__name__}")
    tracker.record_loaded_modules()
    dependency_bindings, dependency_issues = tracker.receipt()
    issues.extend(dependency_issues)
    if installed is not None and not signed_dependency_manifest_matches(
        installed.artifacts,
        dependency_bindings,
    ):
        issues.append("installed_owner_data_dependency_not_in_manifest")
    normalized = sorted({str(code) for code in issues if str(code)})
    result["issue_codes"] = normalized
    if not_run and not after_issues and not dependency_issues:
        result["status"] = "not_run"
    else:
        result["status"] = "passed" if not normalized else "failed"
    result["semantic_projection_hash"] = semantic_projection_hash if not normalized else None
    result["semantic_projection_hash_rule_version"] = semantic_hash_rule if not normalized else None
    result["dependency_bindings"] = dependency_bindings
    result["dependency_aggregate_identity"] = _aggregate_identity(dependency_bindings)
    return result


def main() -> int:
    """Validate one stdin request and emit exactly one machine-readable result."""

    try:
        request = json.loads(sys.stdin.read())
        if not isinstance(request, Mapping):
            request = {}
        result = _validate_request(request)
    except Exception as exc:  # worker must preserve typed failure output
        result = {
            "schema_version": _SCHEMA_VERSION,
            "projection_id": "unknown",
            "validator_id": "unregistered:worker-request",
            "validator_version": "unregistered",
            "status": "failed",
            "bound_aggregate_identity": _aggregate_identity({}),
            "bound_source_identities": {},
            "bound_projection_payload_hash": _aggregate_identity({}),
            "semantic_projection_hash": None,
            "semantic_projection_hash_rule_version": None,
            "dependency_aggregate_identity": _aggregate_identity({}),
            "dependency_bindings": {},
            "issue_codes": [type(exc).__name__],
            "source_payload_equal": None,
            "registry_content_hash": None,
            "registry_projection_hash": None,
            "frozen_semantic_projection_hash": None,
            "recomputed_total_spend_numerator": None,
            "recomputed_total_spend_denominator": None,
            "registry_delta_numerator": None,
            "registry_delta_denominator": None,
            "related_dependency_diagnostic": None,
        }
    sys.stdout.write(json.dumps(result, separators=(",", ":"), sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - subprocess entrypoint
    raise SystemExit(main())
