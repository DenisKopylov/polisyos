"""Surface Source responsibilities for the Fabric baseline inventory."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tools.quality.validation.fabric_best_in_class_common import (
    _existing_paths,
    _has_token,
    _path_exists,
    _python_files_recursive,
    _rel,
    _source_contract_files,
    _status_if,
    _surface,
)


def build_source_surfaces(facts: Mapping[str, Any]) -> list[dict[str, Any]]:
    concrete_connectors = facts["concrete_connectors"]
    connector_export_inventory = facts["connector_export_inventory"]
    entrypoints = facts["entrypoints"]
    fabric_contract_ids = facts["fabric_contract_ids"]
    legacy_contract_ids = facts["legacy_contract_ids"]
    paths = facts["paths"]
    processing_tests = facts["processing_tests"]
    profile_ids = facts["profile_ids"]
    profile_tests = facts["profile_tests"]
    reads = facts["reads"]
    repo_root = facts["repo_root"]
    source_contract_tests = facts["source_contract_tests"]
    source_contract_v2_ids = facts["source_contract_v2_ids"]
    source_exports = facts["source_exports"]
    source_platform_tests = facts["source_platform_tests"]
    source_tree_files = facts["source_tree_files"]
    source_v2_bounded_read_count = facts["source_v2_bounded_read_count"]
    source_v2_dedupe_window_count = facts["source_v2_dedupe_window_count"]
    source_v2_field_policy_coverage_count = facts["source_v2_field_policy_coverage_count"]
    source_v2_non_replayable_reason_count = facts["source_v2_non_replayable_reason_count"]
    source_v2_processing_count = facts["source_v2_processing_count"]
    source_v2_replay_fixture_count = facts["source_v2_replay_fixture_count"]
    source_v2_replay_retention_count = facts["source_v2_replay_retention_count"]
    return [
        _surface(
            surface_id="source_contracts.fabric_registry_snapshot",
            plane="source",
            status=_status_if(bool(fabric_contract_ids)),
            priority="P1",
            title="Fabric connector contract registry snapshot",
            description="Committed source-contract snapshot used by schema governance.",
            source_files=[
                _rel(paths["fabric_contract_snapshot"], repo_root),
                "src/polisyos/fabric/connectors/sources/_contracts/__init__.py",
            ],
            tests=source_contract_tests,
            docs=["docs/reference/fabric/schema-compatibility.md"],
            evidence={
                "contract_snapshot": _rel(paths["fabric_contract_snapshot"], repo_root),
                "contract_count": len(fabric_contract_ids),
                "contract_ids": fabric_contract_ids,
            },
        ),
        _surface(
            surface_id="source_contracts.legacy_connector_snapshot",
            plane="source",
            status=_status_if(bool(legacy_contract_ids)),
            priority="P2",
            title="Legacy connector contract snapshot",
            description="Compatibility snapshot still checked by legacy connector tooling.",
            source_files=[_rel(paths["legacy_contract_snapshot"], repo_root)],
            tests=source_contract_tests,
            docs=["docs/reference/fabric/schema-compatibility.md"],
            evidence={
                "contract_snapshot": _rel(paths["legacy_contract_snapshot"], repo_root),
                "contract_count": len(legacy_contract_ids),
                "contract_ids": legacy_contract_ids,
            },
        ),
        _surface(
            surface_id="source.source_contract_v2_platform",
            plane="source",
            status=_status_if(
                _path_exists(paths["source_contract_v2"])
                and _path_exists(paths["source_contract_schema"])
                and bool(source_contract_v2_ids)
                and source_v2_bounded_read_count == len(source_contract_v2_ids)
                and source_v2_replay_fixture_count == len(source_contract_v2_ids)
                and source_v2_non_replayable_reason_count == 0
                and source_v2_field_policy_coverage_count == len(source_contract_v2_ids)
                and _path_exists(paths["source_contracts_validator"])
                and bool(source_platform_tests)
            ),
            priority="P1",
            title="SourceContract v2 production source platform",
            description=(
                "Contract-first source evidence covering schema, profile, quality, replay, "
                "lineage, access, retention, SLO, owner, reviewer, and docs."
            ),
            source_files=[
                _rel(paths["source_contract_v2"], repo_root),
                _rel(paths["source_contract_schema"], repo_root),
                _rel(paths["source_contract_snapshot_v2"], repo_root),
                _rel(paths["source_contracts_validator"], repo_root),
            ],
            tests=source_platform_tests,
            docs=[
                "docs/reference/fabric/source-platform.md",
                "docs/reference/fabric/connectors.md",
            ],
            evidence={
                "schema": _rel(paths["source_contract_schema"], repo_root),
                "snapshot": _rel(paths["source_contract_snapshot_v2"], repo_root),
                "source_contract_v2_count": len(source_contract_v2_ids),
                "source_contract_v2_ids": source_contract_v2_ids,
                "bounded_read_evidence_count": source_v2_bounded_read_count,
                "replay_fixture_count": source_v2_replay_fixture_count,
                "non_replayable_reason_count": source_v2_non_replayable_reason_count,
                "field_policy_coverage_count": source_v2_field_policy_coverage_count,
            },
        ),
        _surface(
            surface_id="source.processing_guarantee_contracts",
            plane="source",
            status=_status_if(
                _path_exists(paths["processing_guarantees"])
                and _path_exists(paths["processing_guarantee_schema"])
                and _path_exists(paths["processing_guarantees_validator"])
                and source_v2_processing_count == len(source_contract_v2_ids)
                and source_v2_dedupe_window_count == len(source_contract_v2_ids)
                and source_v2_replay_retention_count == len(source_contract_v2_ids)
                and bool(processing_tests)
            ),
            priority="P1",
            title="Processing guarantee, dedupe, and replay-retention contracts",
            description=(
                "SourceContract v2 carries honest batch/stream/CDC/replay guarantee "
                "labels plus idempotency, dedupe-window, replay-retention, "
                "backpressure, and out-of-order policies."
            ),
            source_files=[
                _rel(paths["processing_guarantees"], repo_root),
                _rel(paths["processing_guarantee_schema"], repo_root),
                _rel(paths["source_contract_v2"], repo_root),
                _rel(paths["source_contract_snapshot_v2"], repo_root),
                _rel(paths["processing_guarantees_validator"], repo_root),
            ],
            tests=processing_tests,
            docs=[
                "docs/reference/fabric/processing-guarantees.md",
                "docs/reference/fabric/source-platform.md",
            ],
            evidence={
                "processing_contract_count": source_v2_processing_count,
                "dedupe_window_count": source_v2_dedupe_window_count,
                "replay_retention_count": source_v2_replay_retention_count,
                "schema": _rel(paths["processing_guarantee_schema"], repo_root),
                "validator": _rel(paths["processing_guarantees_validator"], repo_root),
            },
        ),
        _surface(
            surface_id="source.connector_sdk_authoring_helpers",
            plane="source",
            status=_status_if(_path_exists(paths["connector_sdk"]) and bool(source_platform_tests)),
            priority="P1",
            title="Connector SDK authoring helpers",
            description=(
                "Scaffold helpers derive source, profile, contract, replay, quality, "
                "and docs ids before a connector becomes production-visible."
            ),
            source_files=_python_files_recursive(
                repo_root,
                "src/polisyos/fabric/connectors/sdk",
                reads=reads,
            ),
            tests=source_platform_tests,
            docs=["docs/reference/fabric/source-platform.md"],
            evidence={
                "sdk_package": _rel(paths["connector_sdk"], repo_root),
                "profile_matrix": "build_source_profile_matrix",
            },
        ),
        _surface(
            surface_id="source.conformance_harness_v2",
            plane="source",
            status=_status_if(
                _path_exists(paths["conformance_v2"]) and bool(source_platform_tests)
            ),
            priority="P1",
            title="Connector conformance harness v2",
            description=(
                "Harness reuses connector testing v1 and checks SourceContract v2, profile, "
                "schema, quality, replay, lineage, access, retention, and SLO evidence."
            ),
            source_files=[_rel(paths["conformance_v2"], repo_root)],
            tests=source_platform_tests
            + _existing_paths(
                repo_root, ["tests/unit/fabric/connectors/test_protocol_compliance.py"]
            ),
            docs=["docs/reference/fabric/source-platform.md"],
            evidence={
                "validator": "validate_source_conformance_v2",
                "harness": "ConnectorConformanceHarnessV2",
                "bounded_read_check": _has_token(paths["conformance_v2"], "bounded_reads"),
                "report_count": len(source_contract_v2_ids),
            },
        ),
        _surface(
            surface_id="source.connector_entrypoints",
            plane="source",
            status=_status_if(bool(entrypoints)),
            priority="P1",
            title="Production connector entry points",
            description="Install-time discovery surface for production connector components.",
            source_files=["pyproject.toml"],
            tests=_existing_paths(
                repo_root,
                [
                    "tests/unit/fabric/connectors/test_registry.py",
                    "tests/unit/fabric/connectors/test_protocol_compliance.py",
                ],
            ),
            docs=["docs/reference/fabric/connectors.md"],
            evidence={
                "entrypoint_group": "polisyos.fabric_connectors",
                "entrypoint_count": len(entrypoints),
                "entrypoints": entrypoints,
            },
        ),
        _surface(
            surface_id="source.connector_public_exports",
            plane="source",
            status=_status_if(
                bool(concrete_connectors) and connector_export_inventory["inventory_complete"],
                partial_when_false=not connector_export_inventory["inventory_complete"],
            ),
            priority="P1",
            title="Concrete connector public exports",
            description="Concrete connector classes exported from the source package.",
            source_files=[_rel(paths["source_init"], repo_root)],
            tests=_existing_paths(
                repo_root,
                [
                    "tests/unit/fabric/connectors/test_protocol_compliance.py",
                    "tests/unit/fabric/connectors/test_registry.py",
                ],
            ),
            docs=["docs/reference/fabric/connectors.md"],
            evidence={
                "export_count": len(source_exports),
                **connector_export_inventory,
            },
        ),
        _surface(
            surface_id="source.connector_source_modules",
            plane="source",
            status=_status_if(bool(source_tree_files)),
            priority="P2",
            title="Connector source module tree",
            description="Recursive inventory of source connector modules and source-contract modules.",
            source_files=source_tree_files,
            tests=_existing_paths(
                repo_root,
                [
                    "tests/unit/fabric/connectors/test_protocol_compliance.py",
                    "tests/unit/fabric/connectors/test_registry.py",
                    "tests/unit/fabric/connectors/test_contract_system.py",
                ],
            ),
            docs=[
                "docs/reference/fabric/connectors.md",
                "docs/reference/fabric/schema-compatibility.md",
            ],
            evidence={
                "source_tree": "src/polisyos/fabric/connectors/sources/**",
                "source_module_count": len(source_tree_files),
                "source_modules": source_tree_files,
            },
        ),
        _surface(
            surface_id="source.entrypoint_coverage.direct_import_families",
            plane="source",
            status="partial",
            priority="P2",
            title="Connector-family contract identity mapping",
            description=(
                "Connector and SourceContract v2 counts plus validator presence are "
                "observed, but a semantic contract-ID-to-connector-ID mapping is not "
                "established; connector-family identity remains partial."
            ),
            source_files=[
                "pyproject.toml",
                _rel(paths["source_init"], repo_root),
                _rel(paths["source_contract_snapshot_v2"], repo_root),
                _rel(paths["source_contracts_validator"], repo_root),
            ],
            tests=_existing_paths(
                repo_root,
                [
                    "tests/unit/fabric/connectors/test_connector_family_expansion.py",
                    "tests/unit/fabric/connectors/test_registry.py",
                    "tests/repo_quality/tools/test_fabric_best_in_class_inventory.py",
                ],
            ),
            docs=["docs/reference/fabric/connectors.md"],
            evidence={
                "entrypoint_count": len(entrypoints),
                "concrete_connector_count": len(concrete_connectors),
                "source_contract_v2_count": len(source_contract_v2_ids),
                "source_contracts_validator_present": _path_exists(
                    paths["source_contracts_validator"]
                ),
                "mapped_identity_status": "not_established",
                "source_family_state": "partial",
                "identity_binding_gap": (
                    "contract-ID-to-connector-ID semantic binding and a positive test "
                    "are not established"
                ),
            },
        ),
        _surface(
            surface_id="source.builtin_source_profiles",
            plane="source",
            status=_status_if(bool(profile_ids)),
            priority="P1",
            title="Built-in source profile catalog",
            description="Curated profile catalog for source execution policies and connector defaults.",
            source_files=[_rel(paths["builtin_profiles"], repo_root)],
            tests=profile_tests,
            docs=["docs/reference/fabric/profiles.md"],
            evidence={
                "profile_count": len(profile_ids),
                "profile_ids": profile_ids,
            },
        ),
        _surface(
            surface_id="source.http_runtime_base_contract",
            plane="source",
            status="not_applicable",
            priority="P3",
            title="Shared HTTP runtime as production source",
            description=(
                "HTTPConnectorBase and HTTPResilienceProfile are exported runtime primitives, "
                "not standalone production source connectors."
            ),
            source_files=[_rel(paths["source_init"], repo_root)],
            tests=[],
            docs=["docs/reference/fabric/connectors.md"],
            evidence={
                "non_connector_exports": [
                    export
                    for export in source_exports
                    if export in {"HTTPConnectorBase", "HTTPResilienceProfile"}
                ]
            },
        ),
    ]


def append_source_contract_surfaces(
    surfaces: list[dict[str, Any]], facts: Mapping[str, Any]
) -> None:
    fabric_contract_records = facts["fabric_contract_records"]
    paths = facts["paths"]
    repo_root = facts["repo_root"]
    source_contract_tests = facts["source_contract_tests"]
    for contract_id, meta in sorted(fabric_contract_records.items()):
        connector_id = str(meta.get("connector_id", "unknown"))
        dataset_id = str(meta.get("dataset_id", "unknown"))
        surfaces.append(
            _surface(
                surface_id=f"source_contracts.{contract_id}",
                plane="source",
                status="implemented",
                priority="P1",
                title=f"Source contract: {contract_id}",
                description=(
                    "Addressable committed connector contract from the Fabric governance snapshot."
                ),
                source_files=_existing_paths(
                    repo_root, _source_contract_files(contract_id, connector_id)
                ),
                tests=source_contract_tests,
                docs=[
                    "docs/reference/fabric/connectors.md",
                    "docs/reference/fabric/schema-compatibility.md",
                    "docs/reference/fabric/best-in-class-inventory.md",
                ],
                evidence={
                    "contract_snapshot": _rel(paths["fabric_contract_snapshot"], repo_root),
                    "contract_id": contract_id,
                    "connector_id": connector_id,
                    "dataset_id": dataset_id,
                    "schema_id": str(meta.get("schema_id", contract_id)),
                    "schema_version": str(meta.get("schema_version", "unknown")),
                    "content_hash": str(meta.get("content_hash", "")),
                },
            )
        )
    return None
