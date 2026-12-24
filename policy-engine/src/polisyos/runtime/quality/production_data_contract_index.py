"""Read-only scenario binding index for production-data contracts."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polisyos.data_requirement import DataRequirementBasisResolution, DataRequirementSpec

if TYPE_CHECKING:
    from polisyos.fabric import SourceContract

from polisyos.runtime.quality.production_data_paths import (
    bundle_checksum_path,
    contained_path,
    file_identity,
    hash_regular_file,
    normalized_sha256,
    relative_input_path,
)

PRODUCTION_DATA_CONTRACT_INDEX_SCHEMA_VERSION = "policyos.production_data_contract_index.v2"
_SMALL_METADATA_SUFFIXES = {".json", ".toml", ".yaml", ".yml"}
_MAX_SMALL_METADATA_BYTES = 8 * 1024 * 1024

SCENARIO_ADMISSIBLE_REQUIRED_FACETS = (
    "dataset_identity",
    "source_family",
    "source_contract_ref",
    "dictionary_ref",
    "schema_ref",
    "field_refs",
    "unit_refs",
    "geography_refs",
    "time_coverage_refs",
    "freshness_ref",
    "lineage_refs",
    "transformation_refs",
    "quality_assertion_refs",
    "missingness_refs",
    "outlier_refs",
    "construct_validity_refs",
    "claim_bindability_refs",
)
QUALITY_REQUIRED_FACETS = (
    "freshness_ref",
    "construct_validity_refs",
    "outlier_refs",
)
QUALITY_BOUND_FACETS = (
    "freshness_ref",
    "construct_validity_refs",
    "missingness_refs",
    "outlier_refs",
    "claim_bindability_refs",
)

_FACET_ALIASES: dict[str, tuple[str, ...]] = {
    "dataset_identity": (
        "dataset_identity",
        "dataset_identity_ref",
        "dataset_ref",
        "dataset_id",
    ),
    "source_family": (
        "scenario_source_family",
        "source_family",
        "data_source_family",
        "source_family_id",
        "family",
        "dataset_family",
    ),
    "source_rights": (
        "source_rights",
        "rights_scope",
        "data_rights",
        "usage_rights",
        "license",
        "access_rights",
    ),
    "source_contract_ref": (
        "source_contract_ref",
        "source_contract_refs",
        "source_contract_id",
        "source_contract_ids",
        "fabric_source_contract_id",
        "source_contract.id",
        "source_contract.contract.id",
    ),
    "dictionary_ref": (
        "dictionary_ref",
        "dictionary_refs",
        "data_dictionary_ref",
        "data_dictionary_path",
        "dictionary_path",
    ),
    "schema_ref": (
        "schema_ref",
        "schema_refs",
        "schema_path",
        "expected_schema",
        "required_columns",
        "dtype",
    ),
    "field_refs": (
        "field_refs",
        "fields",
        "columns",
        "required_columns",
        "source_column",
        "metric_id",
    ),
    "unit_refs": ("unit_refs", "units", "unit"),
    "geography_refs": (
        "geography_refs",
        "geographies",
        "jurisdiction",
        "geography_patterns",
        "coverage.geographies",
    ),
    "time_coverage_refs": (
        "time_coverage_refs",
        "time_coverage",
        "temporal_coverage",
        "coverage.period_start",
        "coverage.period_end",
        "granularity",
    ),
    "quality_refs": (
        "quality_refs",
        "quality_ref",
        "quality_report_ref",
        "quality_contract",
        "qc_report_path",
        "benchmark_report_path",
        "trust",
    ),
    "missingness_refs": (
        "missingness_refs",
        "missingness_ref",
        "missingness_report_ref",
        "missingness_profile_ref",
        "missingness.ref",
        "missingness.evidence_ref",
        "missingness.limitation_ref",
    ),
    "lineage_refs": (
        "lineage_refs",
        "lineage_ref",
        "source_system",
        "source_table",
        "source_column",
        "connector_id",
        "dataset_id",
        "profile_id",
    ),
    "transformation_refs": (
        "transformation_refs",
        "transformation_ref",
        "transform_refs",
        "transforms",
        "normalization_ref",
        "filters_template",
        "derivation",
    ),
    "derived_feature_bindings": (
        "derived_feature_bindings",
        "derived_feature_binding_refs",
        "derived_features",
        "feature_bindings",
    ),
    "recency_ref": (
        "recency_ref",
        "recency_refs",
        "freshness_timestamp",
        "as_of",
        "as_of_date",
        "updated_at",
        "last_updated_at",
    ),
    "freshness_ref": (
        "freshness_ref",
        "freshness_refs",
        "freshness.evidence_ref",
        "freshness.ref",
        "freshness_timestamp",
        "as_of",
        "as_of_date",
        "updated_at",
        "last_updated_at",
    ),
    "quality_assertion_refs": (
        "quality_assertion_refs",
        "quality_assertion_ref",
        "quality_assertions",
    ),
    "construct_validity_refs": (
        "construct_validity_refs",
        "construct_validity_ref",
        "construct_validity",
        "construct_ref",
        "construct",
        "validity_report_ref",
    ),
    "outlier_refs": (
        "outlier_refs",
        "outlier_ref",
        "outlier_report_ref",
        "outlier_profile_ref",
        "outlier_profile.ref",
        "outliers_ref",
    ),
    "claim_bindability_refs": (
        "claim_bindability_refs",
        "claim_bindability_ref",
        "claim_bindability",
        "claim_binding_refs",
        "claim_bound_refs",
        "claim_evidence_refs",
    ),
}

_LIMITATION_BY_MISSING_FACET = {
    "freshness_ref": (
        "freshness_evidence_missing",
        "Production data lacks freshness evidence for the scenario claim.",
    ),
    "recency_ref": ("recency_timestamp_missing", "Production data lacks a recency timestamp."),
    "construct_validity_refs": (
        "construct_validity_metric_missing",
        "Production data lacks construct-validity evidence for the scenario claim.",
    ),
    "missingness_refs": (
        "missingness_diagnostic_missing",
        "Production data lacks claim-bindable missingness evidence.",
    ),
    "outlier_refs": (
        "outlier_profile_missing",
        "Production data lacks claim-bindable outlier evidence.",
    ),
    "claim_bindability_refs": (
        "claim_bindability_evidence_missing",
        "Production data lacks refs that bind this source to scenario claims.",
    ),
}

_STATUS_FAIL_VALUES = {"fail", "failed", "error", "blocked", "red"}
_STATUS_WARN_VALUES = {"warn", "warning", "degraded", "yellow"}


@dataclass(frozen=True)
class _MappingRead:
    """Parsed mapping and digest for the exact bytes passed to the JSON parser."""

    payload: Mapping[str, Any]
    sha256: str | None
    size_bytes: int | None
    error: str | None = None


@dataclass(frozen=True)
class ProductionDataContractCandidate:
    """One manifest/source-binding/data-contract candidate for scenario evidence."""

    candidate_ref: str
    source_family: str
    bundle_role: str
    contract_id: str | None
    source_binding_id: str | None
    present_facets: tuple[str, ...]
    facet_refs: Mapping[str, Any]
    raw_contract: Mapping[str, Any]
    raw_source_binding: Mapping[str, Any]
    raw_bundle: Mapping[str, Any]
    source_contract_ref: str | None
    source_contract_validation: Mapping[str, Any]
    artifact_integrity: Mapping[str, Any]
    _verified_source_contract: SourceContract | None = field(
        default=None, repr=False, compare=False
    )

    def to_summary(self) -> dict[str, Any]:
        """Return a JSON-friendly non-secret candidate summary."""

        return {
            "candidate_ref": self.candidate_ref,
            "source_family": self.source_family,
            "bundle_role": self.bundle_role,
            "contract_id": self.contract_id,
            "source_binding_id": self.source_binding_id,
            "source_contract_ref": self.source_contract_ref,
            "present_facets": list(self.present_facets),
            "artifact_integrity": dict(self.artifact_integrity),
        }


@dataclass(frozen=True, slots=True)
class SourceContractScopeContext:
    """Explicit in-process requested use and decision time for one requirement.

    This context is supplied by the runtime owner for a specific compiled
    requirement. It does not grant access: the SourceContract owner still checks
    the requested purpose and time against the verified contract terms.
    """

    purpose: str
    decision_time: datetime

    def __post_init__(self) -> None:
        if (
            type(self.purpose) is not str
            or not self.purpose
            or self.purpose != self.purpose.strip()
        ):
            raise ValueError("source_contract_scope_purpose_invalid")
        if (
            not isinstance(self.decision_time, datetime)
            or self.decision_time.tzinfo is None
            or self.decision_time.utcoffset() is None
        ):
            raise ValueError("source_contract_scope_decision_time_not_aware")
        object.__setattr__(self, "decision_time", self.decision_time.astimezone(UTC))

    @property
    def decision_time_text(self) -> str:
        """Return the canonical UTC timestamp passed to the shared scope check."""

        return self.decision_time.isoformat().replace("+00:00", "Z")


class ProductionDataContractIndex:
    """Read production-data manifests and curated contracts for scenario binding."""

    def __init__(
        self,
        *,
        root: Path,
        manifest: Mapping[str, Any],
        data_contracts_path: Path | None,
        source_bindings_path: Path | None,
        source_contracts_path: Path | None,
        candidates: Sequence[ProductionDataContractCandidate],
        bundle_artifact_integrity: Mapping[str, Mapping[str, Any]],
    ) -> None:
        self.root = root
        self.manifest = manifest
        self.data_contracts_path = data_contracts_path
        self.source_bindings_path = source_bindings_path
        self.source_contracts_path = source_contracts_path
        self.candidates = _normalize_candidate_groups(candidates)
        self.bundle_artifact_integrity = {
            role: dict(integrity) for role, integrity in bundle_artifact_integrity.items()
        }

    @classmethod
    def load(cls, root: Path | str) -> ProductionDataContractIndex:
        """Load the read-only contract index rooted at a production_data directory."""

        resolved_root = Path(root).expanduser()
        manifest_path = _regular_file(
            root=resolved_root,
            candidate=resolved_root / "manifest.json",
        )
        manifest = _load_mapping(root=resolved_root, path=manifest_path).payload
        bundles = _manifest_bundles(manifest)
        curated_role, curated_bundle = _curated_bundle(bundles)
        curated_root = _curated_root(resolved_root, bundles)
        curated_directory = _bundle_directory(resolved_root, curated_bundle)
        data_contracts_path = (
            _regular_file(
                root=resolved_root,
                candidate=curated_directory / "data_contracts.json",
            )
            if curated_directory is not None
            else None
        )
        source_bindings_path = (
            _regular_file(
                root=resolved_root,
                candidate=curated_directory / "source_bindings.json",
            )
            if curated_directory is not None
            else None
        )
        source_contracts_path = _source_contracts_path(
            root=resolved_root,
            curated_root=curated_root,
            bundles=bundles,
        )
        base_available = {
            role: row
            for role, row in bundles.items()
            if _required_files_available(resolved_root, row)
        }
        contracts_read = _load_mapping(root=resolved_root, path=data_contracts_path)
        bindings_read = _load_mapping(root=resolved_root, path=source_bindings_path)
        source_contracts_read = _load_mapping(
            root=resolved_root,
            path=source_contracts_path,
        )
        curated_artifacts: dict[str, tuple[Path, _MappingRead]] = {}
        for name, path, result in (
            ("data_contracts.json", data_contracts_path, contracts_read),
            ("source_bindings.json", source_bindings_path, bindings_read),
            ("source_contracts_v2.json", source_contracts_path, source_contracts_read),
        ):
            if path is not None:
                curated_artifacts[name] = (path, result)
        selected_artifacts = {curated_role: curated_artifacts} if curated_role is not None else {}
        bundle_artifact_integrity = {
            role: _bundle_artifact_integrity(
                root=resolved_root,
                bundle=bundle,
                bundle_directory=_bundle_directory(resolved_root, bundle),
                selected_artifacts=selected_artifacts.get(role, {}),
            )
            for role, bundle in bundles.items()
        }
        available = {
            role: row
            for role, row in base_available.items()
            if bundle_artifact_integrity.get(role, {}).get("status") != "failed"
        }
        curated_available = curated_root is not None and (
            curated_role is None or curated_role in available
        )
        source_contracts = (
            _source_contract_index(source_contracts_read.payload) if curated_available else {}
        )
        candidates = _build_candidates(
            root=resolved_root,
            bundles=available,
            contracts=_rows(contracts_read.payload, "contracts") if curated_available else (),
            source_bindings=_rows(bindings_read.payload, "bindings") if curated_available else (),
            source_contracts=source_contracts,
            bundle_artifact_integrity=bundle_artifact_integrity,
            curated_role=curated_role,
        )
        return cls(
            root=resolved_root,
            manifest=manifest,
            data_contracts_path=data_contracts_path,
            source_bindings_path=source_bindings_path,
            source_contracts_path=source_contracts_path,
            candidates=candidates,
            bundle_artifact_integrity=bundle_artifact_integrity,
        )

    def build_scenario_binding_report(
        self,
        scenario_evidence_contract: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Bind data-domain scenario requirements to production-data candidates."""

        legacy_requirements = [
            item
            for item in _rows(scenario_evidence_contract, "requirements")
            if str(item.get("domain") or "").strip().casefold() == "data"
        ]
        spec_rows = _rows(scenario_evidence_contract, "data_requirement_specs")
        specs: Sequence[DataRequirementSpec | Mapping[str, Any]]
        specs = (
            spec_rows
            if spec_rows
            else [
                _data_requirement_spec_from_legacy_requirement(item) for item in legacy_requirements
            ]
        )
        basis_value = scenario_evidence_contract.get("requirement_basis")
        basis_error: str | None = None
        if basis_value is None:
            basis = _unestablished_requirement_basis()
        else:
            try:
                basis = DataRequirementBasisResolution.model_validate(basis_value)
            except (TypeError, ValueError) as exc:
                basis = None
                basis_error = f"requirement_basis_invalid:{type(exc).__name__}"
        producer_report_ref = _to_trimmed_text(
            scenario_evidence_contract.get("producer_report_ref")
        )
        subject_refs = tuple(
            _to_trimmed_text(item)
            for item in scenario_evidence_contract.get("subject_refs") or ()
            if _to_trimmed_text(item)
        )
        rule_version_refs = tuple(
            _to_trimmed_text(item)
            for item in scenario_evidence_contract.get("rule_version_refs") or ()
            if _to_trimmed_text(item)
        )
        input_content_hash = _to_trimmed_text(scenario_evidence_contract.get("input_content_hash"))
        if (
            basis is not None
            and basis.state == "established"
            and (
                not producer_report_ref
                or not subject_refs
                or not rule_version_refs
                or not input_content_hash.startswith("sha256:")
                or producer_report_ref not in basis.source_refs
            )
        ):
            basis_error = "requirement_basis_producer_binding_missing"
            basis = None
        return self.build_data_requirement_binding_report(
            specs,
            scenario_contract_id=scenario_evidence_contract.get("contract_id"),
            scenario_id=scenario_evidence_contract.get("scenario_id"),
            requirement_basis=basis,
            requirement_basis_error=basis_error,
            producer_report_ref=producer_report_ref,
            subject_refs=subject_refs,
            rule_version_refs=rule_version_refs,
            input_content_hash=input_content_hash,
        )

    def build_data_requirement_binding_report(
        self,
        data_requirement_specs: Sequence[DataRequirementSpec | Mapping[str, Any]],
        *,
        scenario_contract_id: object | None = None,
        scenario_id: object | None = None,
        requirement_basis: DataRequirementBasisResolution | None = None,
        requirement_basis_error: str | None = None,
        producer_report_ref: str | None = None,
        subject_refs: Sequence[str] = (),
        rule_version_refs: Sequence[str] = (),
        input_content_hash: str | None = None,
        source_contract_scope_contexts: Mapping[str, SourceContractScopeContext] | None = None,
    ) -> dict[str, Any]:
        """Bind compiled data requirement specs to production-data candidates.

        Args:
            data_requirement_specs: Immutable compiler-owned requirement specs.
            scenario_contract_id: Optional legacy scenario contract reference.
            scenario_id: Optional scenario identity.
            requirement_basis: Producer-backed basis for these requirements.
            requirement_basis_error: Typed refusal when the supplied basis is invalid.
            producer_report_ref: Source compiler report reference.
            subject_refs: Subjects bound by the compiler report.
            rule_version_refs: Rules used to compile the requirements.
            input_content_hash: Content hash for compiler inputs.
            source_contract_scope_contexts: Optional runtime-owned contexts keyed by exact
                compiled requirement ID. Each context supplies a requested purpose and aware
                decision time. It fills missing spec metadata only; mismatches raise, unknown
                IDs raise, and the original specs are never modified.

        A purpose is a requested use, not permission. Fabric checks each requested scope
        against the content-verified SourceContract and blocks missing, expired, or
        disallowed uses.
        """

        specs = tuple(_coerce_data_requirement_spec(item) for item in data_requirement_specs)
        scoped_contexts = _validate_source_contract_scope_contexts(
            specs, source_contract_scope_contexts
        )
        binding_specs = _apply_source_contract_scope_contexts(specs, scoped_contexts)
        requirements = _requirements_from_data_requirement_specs(binding_specs)
        findings = [self.bind_requirement(requirement) for requirement in requirements]
        statuses = [str(item.get("status") or "") for item in findings]
        missing_source_families = sorted(
            {
                str(item.get("expected_family"))
                for item in findings
                if item.get("status") == "blocked"
                and item.get("blocker_code") == "scenario_source_family_absent"
                and item.get("expected_family")
            }
        )
        source_contract_binding_report = _build_source_contract_requirement_bindings(
            data_requirement_specs=binding_specs,
            source_contract_candidates=[
                _candidate_for_data_requirement_adapter(candidate) for candidate in self.candidates
            ],
            selected_candidate_refs=[
                str(item.get("candidate_ref")) for item in findings if item.get("candidate_ref")
            ],
        )
        return {
            "schema_version": PRODUCTION_DATA_CONTRACT_INDEX_SCHEMA_VERSION,
            "capability_reality_status": "implemented",
            "runtime_authority_envelope": _authority_envelope(),
            "compatibility_projection": {
                "scenario_family_authority_status": "sunset_projection_only",
                "replacement": "capability_index_v1",
                "may_not_use_for": [
                    "scenario_family_authority_lookup",
                    "claim_evidence_satisfaction_without_capability_binding",
                ],
            },
            "requirement_source": "compiled_data_requirement_spec",
            "requirement_basis": (
                requirement_basis.model_dump(mode="json") if requirement_basis is not None else None
            ),
            "requirement_basis_error": requirement_basis_error,
            "producer_report_ref": producer_report_ref,
            "subject_refs": list(subject_refs),
            "rule_version_refs": list(rule_version_refs),
            "input_content_hash": input_content_hash,
            "authority_eligible": False,
            "bundle_artifact_integrity": {
                role: dict(integrity) for role, integrity in self.bundle_artifact_integrity.items()
            },
            "root": str(self.root),
            "manifest_path": str(self.root / "manifest.json"),
            "data_contracts_path": str(self.data_contracts_path)
            if self.data_contracts_path
            else None,
            "source_bindings_path": str(self.source_bindings_path)
            if self.source_bindings_path
            else None,
            "source_contracts_path": str(self.source_contracts_path)
            if self.source_contracts_path
            else None,
            "scenario_contract_id": _to_trimmed_text(scenario_contract_id),
            "scenario_id": _to_trimmed_text(scenario_id),
            "candidate_count": len(self.candidates),
            "source_families": sorted(
                {
                    candidate.source_family
                    for candidate in self.candidates
                    if candidate.source_family
                }
            ),
            "summary": {
                "requirements": len(requirements),
                "satisfied": statuses.count("satisfied"),
                "failed": statuses.count("failed"),
                "blocked": statuses.count("blocked"),
            },
            "required_scenario_facets": list(SCENARIO_ADMISSIBLE_REQUIRED_FACETS),
            "compiled_data_requirement_specs": [spec.model_dump(mode="json") for spec in specs],
            "missing_scenario_source_families": missing_source_families,
            "scenario_binding_findings": findings,
            "source_contract_bindings": list(
                source_contract_binding_report.get("source_contract_bindings") or []
            ),
        }

    def bind_requirement(self, requirement: Mapping[str, Any]) -> dict[str, Any]:
        """Bind one data scenario requirement to the best matching candidate."""

        expected_family = _to_trimmed_text(requirement.get("expected_family"))
        required_facets = tuple(
            str(item) for item in requirement.get("required_facets") or () if str(item).strip()
        )
        scope_contexts = _source_contract_scope_contexts(requirement)
        admissible_required_facets = tuple(
            dict.fromkeys((*required_facets, *SCENARIO_ADMISSIBLE_REQUIRED_FACETS))
        )
        matching = [
            candidate
            for candidate in self.candidates
            if candidate.source_family.casefold() == expected_family.casefold()
        ]
        if not matching:
            return {
                "requirement_id": requirement.get("requirement_id"),
                "data_requirement_id": requirement.get("data_requirement_id")
                or requirement.get("requirement_id"),
                "domain": "data",
                "expected_family": expected_family,
                "candidate_ref": None,
                "status": "blocked",
                "binding_status": "blocked",
                "blocker_code": "scenario_source_family_absent",
                "missing_facets": sorted(
                    set(admissible_required_facets) | set(QUALITY_REQUIRED_FACETS)
                ),
                "present_facets": [],
                "claim_bindability_status": "blocked",
                "claim_bound_limitations": [],
                "source_contract_scope_contexts": scope_contexts,
                "selected_refs": [],
                "rejected_refs": [],
                "limitation_refs": [],
                "source_contract_validation": _source_contract_missing_validation(None),
                "artifact_integrity": {},
                "openlineage_facets": {},
                "rejected_candidate_source_families": sorted(
                    {
                        candidate.source_family
                        for candidate in self.candidates
                        if candidate.source_family
                    }
                ),
            }

        candidate_conflicts = [
            conflict
            for item in matching
            if (conflict := _candidate_identity_conflict(item)) is not None
        ]
        usable_candidates = [
            item for item in matching if _candidate_identity_conflict(item) is None
        ]
        if not usable_candidates:
            return _candidate_conflict_finding(
                requirement=requirement,
                expected_family=expected_family,
                required_facets=admissible_required_facets,
                scope_contexts=scope_contexts,
                candidates=matching,
            )

        candidate = _best_candidate(
            usable_candidates,
            admissible_required_facets,
            scope_contexts=scope_contexts,
        )
        present = set(candidate.present_facets)
        missing_required = [facet for facet in admissible_required_facets if facet not in present]
        missing_quality = [facet for facet in QUALITY_REQUIRED_FACETS if facet not in present]
        missing_facets = sorted(set(missing_required + missing_quality))
        source_contract_validation = dict(candidate.source_contract_validation)
        source_contract_status = _to_trimmed_text(
            source_contract_validation.get("status")
        ).casefold()
        if source_contract_status == "pass":
            source_contract_validation["scope_applicability"] = (
                _validate_requirement_scope_contexts(
                    source_contract_validation,
                    scope_contexts,
                    candidate._verified_source_contract,
                )
            )
        else:
            source_contract_validation.pop("scope_applicability", None)
        scope_applicability = source_contract_validation.get("scope_applicability")
        scope_status = (
            _to_trimmed_text(scope_applicability.get("status")).casefold()
            if isinstance(scope_applicability, Mapping)
            else "not_established"
        )
        limitations = _claim_bound_limitations(
            requirement=requirement,
            candidate=candidate,
            missing_facets=missing_facets,
        )
        status = (
            "satisfied"
            if (
                not missing_facets
                and not _has_fail_limitation(limitations)
                and source_contract_status == "pass"
                and scope_status == "pass"
            )
            else "failed"
        )
        binding_status = "selected" if status == "satisfied" else "rejected"
        blocker_code = None if status == "satisfied" else "scenario_data_contract_incomplete"
        source_contract_blocker = _source_contract_blocker_code(source_contract_validation)
        if status != "satisfied" and source_contract_blocker:
            blocker_code = source_contract_blocker
        elif status != "satisfied" and scope_status != "pass":
            blocker_code = (
                _to_trimmed_text(scope_applicability.get("reason_code"))
                if isinstance(scope_applicability, Mapping)
                else "source_contract_scope_applicability_not_established"
            )
        limitation_refs = [
            str(item.get("limitation_ref"))
            for item in limitations
            if str(item.get("limitation_ref") or "").strip()
        ]
        selected_refs = [candidate.candidate_ref] if status == "satisfied" else []
        rejected_refs = set([] if status == "satisfied" else [candidate.candidate_ref])
        for conflict in candidate_conflicts:
            rejected_refs.update(str(item) for item in conflict.get("candidate_refs", ()))
        rejected_refs.difference_update(selected_refs)
        return {
            "requirement_id": requirement.get("requirement_id"),
            "data_requirement_id": requirement.get("data_requirement_id")
            or requirement.get("requirement_id"),
            "domain": "data",
            "expected_family": expected_family,
            "candidate_ref": candidate.candidate_ref,
            "status": status,
            "binding_status": binding_status,
            "blocker_code": blocker_code,
            "missing_facets": missing_facets,
            "source_contract_scope_contexts": scope_contexts,
            "present_facets": sorted(present),
            "facet_refs": {
                str(key): _json_like(value) for key, value in candidate.facet_refs.items()
            },
            "source_family": candidate.source_family,
            "bundle_role": candidate.bundle_role,
            "contract_id": candidate.contract_id,
            "source_binding_id": candidate.source_binding_id,
            "source_contract_ref": candidate.source_contract_ref,
            "source_contract_validation": source_contract_validation,
            "artifact_integrity": dict(candidate.artifact_integrity),
            "selected_refs": selected_refs,
            "rejected_refs": sorted(rejected_refs),
            "candidate_identity_conflicts": candidate_conflicts,
            "limitation_refs": limitation_refs,
            "openlineage_facets": _openlineage_facets(
                candidate,
                source_contract_validation=source_contract_validation,
            ),
            "claim_bindability_status": _claim_bindability_status(
                status=status,
                missing_facets=missing_facets,
                limitations=limitations,
            ),
            "claim_bound_limitations": limitations,
        }


def _unestablished_requirement_basis() -> DataRequirementBasisResolution:
    """Fail closed when a legacy scenario contract omitted its producer basis."""

    return DataRequirementBasisResolution(
        state="not_established",
        source="not_established",
        basis_grade="not_established",
        reason_codes=("legacy_report_basis_not_carried",),
    )


def _coerce_data_requirement_spec(
    spec: DataRequirementSpec | Mapping[str, Any],
) -> DataRequirementSpec:
    if isinstance(spec, DataRequirementSpec):
        return spec
    return DataRequirementSpec.model_validate(spec)


def _build_source_contract_requirement_bindings(**kwargs: object) -> dict[str, Any]:
    adapter = importlib.import_module("polisyos.fabric.catalog.data_requirement_adapter")
    return adapter.build_source_contract_requirement_bindings(**kwargs)


def _validate_source_contract_scope_applicability(
    validation: Mapping[str, Any],
    *,
    purpose: object,
    decision_time: object,
    verified_source_contract: object | None,
) -> Mapping[str, Any]:
    """Reuse Fabric's canonical purpose and decision-time check for this binding."""

    adapter = importlib.import_module("polisyos.fabric.catalog.data_requirement_adapter")
    return adapter.validate_source_contract_scope_applicability(
        validation,
        purpose=purpose,
        decision_time=decision_time,
        verified_source_contract=verified_source_contract,
    )


def _source_contract_scope_contexts(
    requirement: Mapping[str, Any],
) -> list[dict[str, Any]]:
    contexts = requirement.get("source_contract_scope_contexts")
    if isinstance(contexts, Sequence) and not isinstance(contexts, str | bytes | bytearray):
        rows = [dict(item) for item in contexts if isinstance(item, Mapping)]
        if rows:
            return rows
    return [
        {
            "requirement_id": requirement.get("requirement_id"),
            "purpose": requirement.get("source_contract_purpose"),
            "decision_time": requirement.get("source_contract_decision_time"),
        }
    ]


def _validate_requirement_scope_contexts(
    validation: Mapping[str, Any],
    contexts: Sequence[Mapping[str, Any]],
    verified_source_contract: object | None,
) -> dict[str, Any]:
    """Require the shared source-contract scope check to pass for every grouped spec."""

    outcomes: list[dict[str, Any]] = []
    for context in contexts:
        outcome = dict(
            _validate_source_contract_scope_applicability(
                validation,
                purpose=context.get("purpose"),
                decision_time=context.get("decision_time"),
                verified_source_contract=verified_source_contract,
            )
        )
        outcomes.append(
            {
                "requirement_id": _to_trimmed_text(context.get("requirement_id")) or None,
                "source_contract_purpose": context.get("purpose"),
                "source_contract_decision_time": (
                    outcome.get("decision_time")
                    or _to_trimmed_text(context.get("decision_time"))
                    or None
                ),
                "status": outcome.get("status"),
                "reason_code": outcome.get("reason_code"),
                "reason_codes": list(outcome.get("reason_codes") or ()),
                "purpose_status": outcome.get("purpose_status"),
                "term_status": outcome.get("term_status"),
            }
        )
    if len(outcomes) == 1:
        scope = dict(
            _validate_source_contract_scope_applicability(
                validation,
                purpose=contexts[0].get("purpose"),
                decision_time=contexts[0].get("decision_time"),
                verified_source_contract=verified_source_contract,
            )
        )
    else:
        reason_codes = list(
            dict.fromkeys(code for outcome in outcomes for code in outcome["reason_codes"] if code)
        )
        scope = {
            "status": "pass"
            if outcomes and all(row["status"] == "pass" for row in outcomes)
            else "blocked",
            "reason_code": reason_codes[0] if reason_codes else None,
            "reason_codes": reason_codes,
            "source_contract_id": validation.get("source_contract_id")
            or validation.get("source_contract_ref"),
            "source_contract_version": validation.get("source_contract_version"),
            "content_hash": validation.get("content_hash"),
            "purpose_status": _combined_scope_dimension_status(outcomes, "purpose_status"),
            "term_status": _combined_scope_dimension_status(outcomes, "term_status"),
        }
    scope["decision_contexts"] = outcomes
    return scope


def _combined_scope_dimension_status(outcomes: Sequence[Mapping[str, Any]], field: str) -> str:
    statuses = {_to_trimmed_text(row.get(field)).casefold() for row in outcomes}
    if statuses == {"pass"}:
        return "pass"
    if "blocked" in statuses:
        return "blocked"
    return "not_established"


_SOURCE_CONTRACT_SCOPE_PURPOSE_KEY = "source_contract_purpose"
_SOURCE_CONTRACT_SCOPE_DECISION_TIME_KEY = "source_contract_decision_time"


def _validate_source_contract_scope_contexts(
    specs: Sequence[DataRequirementSpec],
    contexts: Mapping[str, SourceContractScopeContext] | None,
) -> dict[str, SourceContractScopeContext]:
    """Validate exact requirement joins and the typed runtime scope input."""

    if contexts is None:
        return {}
    if not isinstance(contexts, Mapping):
        raise TypeError("source_contract_scope_contexts_must_be_a_mapping")
    requirement_ids = [spec.requirement_id for spec in specs]
    if len(requirement_ids) != len(set(requirement_ids)):
        raise ValueError("source_contract_scope_requirement_id_ambiguous")
    known_ids = set(requirement_ids)
    validated: dict[str, SourceContractScopeContext] = {}
    for requirement_id, context in contexts.items():
        if (
            type(requirement_id) is not str
            or not requirement_id
            or requirement_id != requirement_id.strip()
        ):
            raise ValueError("source_contract_scope_requirement_id_invalid")
        if requirement_id not in known_ids:
            raise ValueError("source_contract_scope_requirement_id_unknown")
        if type(context) is not SourceContractScopeContext:
            raise TypeError("source_contract_scope_context_must_be_typed")
        validated[requirement_id] = SourceContractScopeContext(
            purpose=context.purpose,
            decision_time=context.decision_time,
        )
    return validated


def _apply_source_contract_scope_contexts(
    specs: Sequence[DataRequirementSpec],
    contexts: Mapping[str, SourceContractScopeContext],
) -> tuple[DataRequirementSpec, ...]:
    """Apply runtime context to copies, refusing any disagreement with declared scope."""

    scoped: list[DataRequirementSpec] = []
    for spec in specs:
        context = contexts.get(spec.requirement_id)
        if context is None:
            scoped.append(spec)
            continue
        metadata = dict(spec.metadata)
        supplied = (
            (_SOURCE_CONTRACT_SCOPE_PURPOSE_KEY, context.purpose),
            (_SOURCE_CONTRACT_SCOPE_DECISION_TIME_KEY, context.decision_time_text),
        )
        changed = False
        for key, value in supplied:
            if key in metadata:
                if not _source_contract_scope_value_matches(key, metadata[key], context):
                    raise ValueError("source_contract_scope_context_conflicts_with_spec")
                continue
            metadata[key] = value
            changed = True
        if not changed:
            scoped.append(spec)
            continue
        payload = spec.model_dump(mode="python")
        payload["metadata"] = metadata
        scoped.append(DataRequirementSpec.model_validate(payload))
    return tuple(scoped)


def _source_contract_scope_value_matches(
    key: str, declared: object, context: SourceContractScopeContext
) -> bool:
    """Compare declared metadata without coercing malformed purpose or time values."""

    if key == _SOURCE_CONTRACT_SCOPE_PURPOSE_KEY:
        return type(declared) is str and declared == context.purpose
    if key != _SOURCE_CONTRACT_SCOPE_DECISION_TIME_KEY:
        return False
    parsed: datetime
    if isinstance(declared, datetime):
        parsed = declared
    elif isinstance(declared, str):
        try:
            parsed = datetime.fromisoformat(declared.strip().replace("Z", "+00:00"))
        except ValueError:
            return False
    else:
        return False
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return False
    return parsed.astimezone(UTC) == context.decision_time


def _requirement_from_data_requirement_spec(
    spec: DataRequirementSpec,
    source_family: str,
) -> dict[str, Any]:
    claim_scope = spec.metadata.get("claim_scope")
    return {
        "requirement_id": spec.requirement_id,
        "data_requirement_id": spec.requirement_id,
        "domain": "data",
        "expected_family": source_family,
        "required_facets": list(spec.mandatory_facets),
        "claim_scope": list(claim_scope) if isinstance(claim_scope, list) else [spec.claim_id],
        "jurisdiction": spec.scope.jurisdiction,
        "temporal_scope": spec.scope.time,
        "authority_scope": list(spec.authority_profile_refs),
        "instrument_type": spec.claim_type,
        "beneficiary_class": spec.scope.population,
        "source_contract_purpose": spec.metadata.get("source_contract_purpose"),
        "source_contract_decision_time": spec.metadata.get("source_contract_decision_time"),
        "source_contract_scope_contexts": [
            {
                "requirement_id": spec.requirement_id,
                "purpose": spec.metadata.get("source_contract_purpose"),
                "decision_time": spec.metadata.get("source_contract_decision_time"),
            }
        ],
        "rights_scope": "compiled_data_requirement",
        "data_requirement_schema_version": spec.schema_version,
    }


def _requirements_from_data_requirement_specs(
    specs: Sequence[DataRequirementSpec],
) -> list[dict[str, Any]]:
    requirements_by_family: dict[str, dict[str, Any]] = {}
    for spec in specs:
        for source_family in spec.required_data_families:
            requirement = _requirement_from_data_requirement_spec(spec, source_family)
            existing = requirements_by_family.get(source_family)
            if existing is None:
                requirement["data_requirement_ids"] = [spec.requirement_id]
                requirements_by_family[source_family] = requirement
                continue
            existing["required_facets"] = list(
                dict.fromkeys(
                    [
                        *(existing.get("required_facets") or ()),
                        *requirement["required_facets"],
                    ]
                )
            )
            existing["claim_scope"] = list(
                dict.fromkeys(
                    [
                        *(existing.get("claim_scope") or ()),
                        *requirement["claim_scope"],
                    ]
                )
            )
            existing["authority_scope"] = list(
                dict.fromkeys(
                    [
                        *(existing.get("authority_scope") or ()),
                        *requirement["authority_scope"],
                    ]
                )
            )
            existing.setdefault("data_requirement_ids", []).append(spec.requirement_id)
            existing.setdefault("source_contract_scope_contexts", []).extend(
                requirement.get("source_contract_scope_contexts") or ()
            )
    return list(requirements_by_family.values())


def _data_requirement_spec_from_legacy_requirement(
    requirement: Mapping[str, Any],
) -> DataRequirementSpec:
    expected_family = _to_trimmed_text(requirement.get("expected_family")) or "production_data"
    required_facets = tuple(
        dict.fromkeys(
            str(item)
            for item in (
                *(requirement.get("required_facets") or ()),
                *SCENARIO_ADMISSIBLE_REQUIRED_FACETS,
            )
            if str(item).strip()
        )
    )
    requirement_id = _to_trimmed_text(requirement.get("requirement_id")) or (
        f"scenario:data:{expected_family}"
    )
    claim_scope = tuple(
        str(item)
        for item in requirement.get("claim_scope") or ("major_recommendations",)
        if str(item).strip()
    )
    authority_scope = tuple(
        str(item)
        for item in requirement.get("authority_scope") or ("scenario_evidence_contract",)
        if str(item).strip()
    )
    return DataRequirementSpec(
        requirement_id=requirement_id,
        claim_id=requirement_id,
        claim_family="legacy_scenario_requirement",
        claim_type="source_quality",
        claim_use="decision_support",
        required_data_families=(expected_family,),
        scope={
            "population": _to_trimmed_text(requirement.get("beneficiary_class"))
            or "scenario_population",
            "geography": _to_trimmed_text(requirement.get("jurisdiction")) or "scenario_geography",
            "time": _to_trimmed_text(requirement.get("temporal_scope")) or "scenario_time",
            "time_role": "observation_time",
            "jurisdiction": _to_trimmed_text(requirement.get("jurisdiction")) or None,
        },
        recency_horizon="P90D",
        lineage_strictness="strict",
        quality_minima={
            "min_quality_score": 0.8,
            "min_completeness": 0.95,
            "required_quality_refs": ["quality_assertion_refs", "construct_validity_refs"],
        },
        missingness_tolerance=0.05,
        transformation_tolerance="traceable",
        admissibility_predicates=(
            "source_family_matches_compiled_requirement",
            "source_contract_active",
            "observation_time_covers_claim_time",
            "lineage_preserves_required_transformations",
            "missingness_within_tolerance",
        ),
        mandatory_facets=required_facets,
        facet_refs=claim_scope,
        obligation_refs=(requirement_id,),
        concept_spine_refs=claim_scope or (f"concept://scenario/{expected_family}",),
        authority_profile_refs=authority_scope,
        source_requirement_refs=(requirement_id,),
        metadata={
            "legacy_bridge": "scenario_evidence_contract.data_requirement",
            "claim_scope": list(claim_scope),
            "producer_owner": requirement.get("producer_owner"),
            "reader_owner": requirement.get("reader_owner"),
            "source_contract_purpose": requirement.get("source_contract_purpose"),
            "source_contract_decision_time": requirement.get("source_contract_decision_time"),
        },
    )


def _candidate_for_data_requirement_adapter(
    candidate: ProductionDataContractCandidate,
) -> dict[str, Any]:
    return {
        "candidate_ref": candidate.candidate_ref,
        "source_family": candidate.source_family,
        "present_facets": list(candidate.present_facets),
        "source_contract_validation": dict(candidate.source_contract_validation),
        "_verified_source_contract_model": candidate._verified_source_contract,
        "artifact_integrity": dict(candidate.artifact_integrity),
    }


def _build_candidates(
    *,
    root: Path,
    bundles: Mapping[str, Mapping[str, Any]],
    contracts: Sequence[Mapping[str, Any]],
    source_bindings: Sequence[Mapping[str, Any]],
    source_contracts: Mapping[str, Mapping[str, Any]],
    bundle_artifact_integrity: Mapping[str, Mapping[str, Any]],
    curated_role: str | None,
) -> tuple[ProductionDataContractCandidate, ...]:
    contracts_by_id: dict[str, list[Mapping[str, Any]]] = {}
    for contract in contracts:
        if contract_id := _contract_id(contract):
            contracts_by_id.setdefault(contract_id, []).append(contract)
    emitted: list[ProductionDataContractCandidate] = []
    actual_curated_role, curated_bundle = _curated_bundle(bundles)
    curated_role = curated_role or actual_curated_role

    for binding in source_bindings:
        contract_id = _contract_id(binding)
        matching_contracts = contracts_by_id.get(contract_id or "") or [{}]
        for contract in sorted(matching_contracts, key=_stable_json_content_key):
            candidate = _candidate_from_rows(
                root=root,
                bundle_role=_to_trimmed_text(binding.get("bundle_role")) or "curated",
                bundle=curated_bundle,
                contract=contract,
                source_binding=binding,
                source_contracts=source_contracts,
                artifact_integrity=bundle_artifact_integrity.get(curated_role or "curated", {}),
            )
            if candidate is not None:
                emitted.append(candidate)

    bound_contract_ids = {_contract_id(binding) for binding in source_bindings}
    for contract in sorted(contracts, key=_stable_json_content_key):
        if _contract_id(contract) in bound_contract_ids:
            continue
        candidate = _candidate_from_rows(
            root=root,
            bundle_role=_to_trimmed_text(contract.get("bundle_role")) or "curated",
            bundle=curated_bundle,
            contract=contract,
            source_binding={},
            source_contracts=source_contracts,
            artifact_integrity=bundle_artifact_integrity.get(curated_role or "curated", {}),
        )
        if candidate is not None:
            emitted.append(candidate)

    has_curated_rows = bool(contracts or source_bindings)
    for role, bundle in sorted(bundles.items()):
        if has_curated_rows and role == curated_role:
            continue
        candidate = _candidate_from_rows(
            root=root,
            bundle_role=str(role),
            bundle=bundle,
            contract={},
            source_binding={},
            source_contracts=(
                source_contracts
                if bundle_artifact_integrity.get(curated_role or "curated", {}).get("status")
                == "verified"
                else {}
            ),
            artifact_integrity=bundle_artifact_integrity.get(str(role), {}),
        )
        if candidate is not None:
            emitted.append(candidate)
    return tuple(emitted)


def _candidate_from_rows(
    *,
    root: Path,
    bundle_role: str,
    bundle: Mapping[str, Any],
    contract: Mapping[str, Any],
    source_binding: Mapping[str, Any],
    source_contracts: Mapping[str, Mapping[str, Any]],
    artifact_integrity: Mapping[str, Any],
) -> ProductionDataContractCandidate | None:
    rows = (source_binding, contract, bundle)
    source_family = (
        _source_family(source_binding)
        or _source_family(contract)
        or _source_family(bundle)
        or bundle_role
    )
    contract_id = _contract_id(contract) or _contract_id(source_binding)
    source_binding_id = _binding_id(source_binding)
    version_ref = (
        contract_id
        or source_binding_id
        or _to_trimmed_text(bundle.get("version_id"))
        or _to_trimmed_text(bundle.get("path"))
        or bundle_role
    )
    if not source_family or not version_ref:
        return None
    facet_refs = {
        facet: value
        for facet, value in (
            (facet, _facet_ref(root=root, rows=rows, facet=facet)) for facet in _FACET_ALIASES
        )
        if _present(value)
    }
    source_contract_ref = _source_contract_ref(facet_refs.get("source_contract_ref"))
    source_contract_validation = dict(
        _validate_source_contract_ref(
            source_contract_ref=source_contract_ref,
            rows=rows,
            source_contracts=source_contracts,
        )
    )
    verified_source_contract = source_contract_validation.pop(
        "_verified_source_contract_model", None
    )
    integrity_status = artifact_integrity.get("status")
    if source_contract_validation.get("status") == "pass" and integrity_status != "verified":
        source_contract_validation = {
            **source_contract_validation,
            "status": "blocked",
            "reason_code": "source_contract_artifact_unverified",
            "artifact_integrity_status": integrity_status,
        }
    missing_binding_identity = [
        name
        for name, value in (
            ("contract_id", contract_id),
            ("source_binding_id", source_binding_id),
        )
        if not _to_trimmed_text(value)
    ]
    if missing_binding_identity:
        source_contract_validation = {
            **source_contract_validation,
            "candidate_binding_identity_status": "not_established",
            "candidate_binding_identity_missing": missing_binding_identity,
        }
        if _to_trimmed_text(source_contract_validation.get("status")).casefold() == "pass":
            source_contract_validation.update(
                {
                    "status": "blocked",
                    "reason_code": (
                        "data_contract_identity_missing"
                        if "contract_id" in missing_binding_identity
                        else "source_binding_identity_missing"
                    ),
                }
            )
    if _to_trimmed_text(source_contract_validation.get("status")).casefold() != "pass":
        source_contract_validation.pop("scope_applicability", None)
        facet_refs.pop("source_contract_ref", None)
    return ProductionDataContractCandidate(
        candidate_ref=(
            f"production_data:{bundle_role}:{source_family}:{_safe_ref_component(version_ref)}"
        ),
        source_family=source_family,
        bundle_role=bundle_role,
        contract_id=contract_id,
        source_binding_id=source_binding_id,
        present_facets=tuple(sorted(facet_refs)),
        facet_refs=facet_refs,
        raw_contract=contract,
        raw_source_binding=source_binding,
        raw_bundle=bundle,
        source_contract_ref=source_contract_ref,
        source_contract_validation=source_contract_validation,
        artifact_integrity=dict(artifact_integrity),
        _verified_source_contract=(
            verified_source_contract
            if _to_trimmed_text(source_contract_validation.get("status")).casefold() == "pass"
            else None
        ),
    )


def _claim_bound_limitations(
    *,
    requirement: Mapping[str, Any],
    candidate: ProductionDataContractCandidate,
    missing_facets: Sequence[str],
) -> list[dict[str, Any]]:
    limitations: list[dict[str, Any]] = []
    for facet in QUALITY_BOUND_FACETS:
        if facet in missing_facets:
            code, message = _LIMITATION_BY_MISSING_FACET[facet]
            limitations.append(
                _limitation(
                    requirement=requirement,
                    candidate=candidate,
                    facet=facet,
                    code=code,
                    severity="fail",
                    degrade_reason=message,
                )
            )

    missingness_status = _diagnostic_status(
        candidate.raw_contract.get("missingness")
        or candidate.raw_contract.get("missingness_diagnostics")
        or candidate.raw_source_binding.get("missingness")
    )
    if missingness_status in {"fail", "warn"}:
        limitations.append(
            _limitation(
                requirement=requirement,
                candidate=candidate,
                facet="missingness_refs",
                code="production_data_missingness_high",
                severity=missingness_status,
                degrade_reason="Production data has unresolved missingness risk.",
            )
        )

    outlier_status = _diagnostic_status(
        candidate.raw_contract.get("outlier_profile")
        or candidate.raw_contract.get("outliers")
        or candidate.raw_source_binding.get("outlier_profile")
    )
    if outlier_status in {"fail", "warn"}:
        limitations.append(
            _limitation(
                requirement=requirement,
                candidate=candidate,
                facet="outlier_refs",
                code="production_data_outlier_ratio_high",
                severity=outlier_status,
                degrade_reason="Production data has unresolved numeric outlier risk.",
            )
        )
    return _dedupe_limitations(limitations)


def _limitation(
    *,
    requirement: Mapping[str, Any],
    candidate: ProductionDataContractCandidate,
    facet: str,
    code: str,
    severity: str,
    degrade_reason: str,
) -> dict[str, Any]:
    requirement_id = _to_trimmed_text(requirement.get("requirement_id")) or "scenario:data:unknown"
    return {
        "code": code,
        "facet": facet,
        "severity": severity,
        "claim_scope": [
            str(item) for item in requirement.get("claim_scope") or () if str(item).strip()
        ],
        "limitation_ref": (
            _explicit_limitation_ref(candidate, facet) or f"limitation:{requirement_id}:{facet}"
        ),
        "degrade_reason": degrade_reason,
        "candidate_ref": candidate.candidate_ref,
        "claim_bindable": True,
    }


def _stable_json_content_key(value: object) -> str:
    """Return a stable JSON key for one parsed production-data value."""

    return json.dumps(
        _json_like(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _candidate_content_key(
    candidate: ProductionDataContractCandidate,
    *,
    include_artifact_integrity: bool = True,
) -> str:
    """Bind the candidate's complete parsed identity, evidence and integrity payload."""

    payload = {
        "candidate_ref": candidate.candidate_ref,
        "source_family": candidate.source_family,
        "bundle_role": candidate.bundle_role,
        "contract_id": candidate.contract_id,
        "source_binding_id": candidate.source_binding_id,
        "present_facets": candidate.present_facets,
        "facet_refs": candidate.facet_refs,
        "raw_contract": candidate.raw_contract,
        "raw_source_binding": candidate.raw_source_binding,
        "source_contract_ref": candidate.source_contract_ref,
        "source_contract_validation": candidate.source_contract_validation,
    }
    if include_artifact_integrity:
        payload["raw_bundle"] = candidate.raw_bundle
        payload["artifact_integrity"] = candidate.artifact_integrity
    return _stable_json_content_key(payload)


def _candidate_source_contract_terms(candidate: ProductionDataContractCandidate) -> object:
    """Return normalized allowed/disallowed uses recorded by the verified contract."""

    evidence = candidate.source_contract_validation.get("source_contract_evidence")
    if isinstance(evidence, Sequence) and not isinstance(evidence, (str, bytes, bytearray)):
        terms = [
            row.get("terms")
            for row in evidence
            if isinstance(row, Mapping) and isinstance(row.get("terms"), Mapping)
        ]
    else:
        terms = []
    if terms:
        return terms
    verified = candidate._verified_source_contract
    model_dump = getattr(verified, "model_dump", None)
    if callable(model_dump):
        payload = model_dump(mode="json", by_alias=True)
        if isinstance(payload, Mapping):
            return payload.get("terms")
    return None


def _candidate_scope_projection(candidate: ProductionDataContractCandidate) -> dict[str, Any]:
    """Return source and scenario scope inputs that can change candidate use."""

    verified_source: object | None = None
    model_dump = getattr(candidate._verified_source_contract, "model_dump", None)
    if callable(model_dump):
        payload = model_dump(mode="json", by_alias=True)
        if isinstance(payload, Mapping):
            verified_source = payload.get("source")
    return {
        "connector_id": candidate.raw_source_binding.get("connector_id"),
        "dataset_id": candidate.raw_source_binding.get("dataset_id"),
        "profile_id": candidate.raw_source_binding.get("profile_id"),
        "source_contract_source": verified_source,
        "contract_scope": candidate.raw_contract.get("scope"),
        "scope_refs": candidate.raw_contract.get("scope_refs"),
        "geography_refs": candidate.facet_refs.get("geography_refs"),
        "time_coverage_refs": candidate.facet_refs.get("time_coverage_refs"),
    }


def _candidate_purpose_projection(candidate: ProductionDataContractCandidate) -> dict[str, Any]:
    """Return purpose declarations that can change whether a source may be used."""

    return {
        "source_contract_terms": _candidate_source_contract_terms(candidate),
        "binding_purpose": candidate.raw_source_binding.get("source_contract_purpose")
        or candidate.raw_source_binding.get("purpose"),
        "contract_purpose": candidate.raw_contract.get("source_contract_purpose")
        or candidate.raw_contract.get("purpose"),
    }


def _candidate_conflict_reason_codes(
    candidates: Sequence[ProductionDataContractCandidate],
) -> list[str]:
    """Name the source contract dimensions that disagree within one identity."""

    projections: tuple[tuple[str, Any], ...] = (
        (
            "source_contract_identity_conflict",
            lambda item: item.source_contract_ref,
        ),
        (
            "source_contract_version_conflict",
            lambda item: item.source_contract_validation.get("source_contract_version")
            or item.raw_contract.get("version"),
        ),
        (
            "source_contract_status_conflict",
            lambda item: item.source_contract_validation.get("source_contract_status")
            or item.raw_contract.get("status"),
        ),
        ("source_contract_scope_conflict", _candidate_scope_projection),
        ("source_contract_purpose_conflict", _candidate_purpose_projection),
        (
            "source_contract_content_hash_conflict",
            lambda item: {
                "content_hash": item.source_contract_validation.get("content_hash"),
                "computed_content_hash": item.source_contract_validation.get(
                    "computed_content_hash"
                ),
                "content_hash_status": item.source_contract_validation.get("content_hash_status"),
                "artifact_integrity": item.artifact_integrity,
            },
        ),
        (
            "data_contract_facets_conflict",
            lambda item: {
                "present_facets": item.present_facets,
                "facet_refs": item.facet_refs,
            },
        ),
        (
            "source_binding_identity_conflict",
            lambda item: item.source_binding_id,
        ),
    )
    reasons = [
        reason
        for reason, project in projections
        if len({_stable_json_content_key(project(candidate)) for candidate in candidates}) > 1
    ]
    return sorted(reasons or ["source_candidate_content_conflict"])


def _candidate_conflict_record(candidate: ProductionDataContractCandidate) -> dict[str, Any]:
    validation = candidate.source_contract_validation
    stable_content_key = _candidate_content_key(candidate, include_artifact_integrity=False)
    return {
        "candidate_ref": candidate.candidate_ref,
        "candidate_content_sha256": "sha256:"
        + hashlib.sha256(stable_content_key.encode()).hexdigest(),
        "contract_id": candidate.contract_id,
        "source_binding_id": candidate.source_binding_id,
        "source_contract_ref": candidate.source_contract_ref,
        "source_contract_version": validation.get("source_contract_version"),
        "source_contract_status": validation.get("source_contract_status"),
        "source_contract_content_hash": validation.get("content_hash"),
        "source_contract_content_hash_status": validation.get("content_hash_status"),
        "scope": _candidate_scope_projection(candidate),
        "purpose": _candidate_purpose_projection(candidate),
    }


def _candidate_identity_conflict(
    candidate: ProductionDataContractCandidate,
) -> dict[str, Any] | None:
    conflict = candidate.source_contract_validation.get("candidate_identity_conflict")
    return dict(conflict) if isinstance(conflict, Mapping) else None


def _candidate_conflict_validation(
    candidates: Sequence[ProductionDataContractCandidate],
) -> dict[str, Any]:
    records = [_candidate_conflict_record(candidate) for candidate in candidates]
    candidate_refs = sorted({candidate.candidate_ref for candidate in candidates})
    conflict = {
        "status": "contested",
        "review_action": "review_required",
        "reason_code": "source_candidate_conflict",
        "reason_codes": _candidate_conflict_reason_codes(candidates),
        "source_identity": {
            "bundle_role": candidates[0].bundle_role,
            "source_family": candidates[0].source_family,
            "candidate_ref": candidates[0].candidate_ref,
        },
        "candidate_refs": candidate_refs,
        "records": records,
    }
    validation = dict(candidates[0].source_contract_validation)
    validation.pop("scope_applicability", None)
    validation.update(
        {
            "status": "blocked",
            "reason_code": "source_contract_conflict",
            "candidate_identity_conflict": conflict,
        }
    )
    source_contract_evidence: dict[str, Mapping[str, Any]] = {}
    for candidate in candidates:
        evidence = candidate.source_contract_validation.get("source_contract_evidence")
        if not isinstance(evidence, Sequence) or isinstance(evidence, (str, bytes, bytearray)):
            continue
        stable_content_key = _candidate_content_key(
            candidate,
            include_artifact_integrity=False,
        )
        candidate_digest = "sha256:" + hashlib.sha256(stable_content_key.encode()).hexdigest()
        for row in evidence:
            if not isinstance(row, Mapping):
                continue
            item = {
                **dict(row),
                "candidate_ref": candidate.candidate_ref,
                "candidate_content_sha256": candidate_digest,
            }
            source_contract_evidence[_stable_json_content_key(item)] = item
    if source_contract_evidence:
        validation["source_contract_evidence"] = [
            source_contract_evidence[key] for key in sorted(source_contract_evidence)
        ]
    for field_name, projection in (
        (
            "source_contract_ref",
            lambda item: item.source_contract_ref,
        ),
        (
            "source_contract_version",
            lambda item: item.source_contract_validation.get("source_contract_version"),
        ),
        (
            "source_contract_status",
            lambda item: item.source_contract_validation.get("source_contract_status"),
        ),
        (
            "content_hash",
            lambda item: item.source_contract_validation.get("content_hash"),
        ),
        (
            "computed_content_hash",
            lambda item: item.source_contract_validation.get("computed_content_hash"),
        ),
        (
            "content_hash_status",
            lambda item: item.source_contract_validation.get("content_hash_status"),
        ),
    ):
        values = {_stable_json_content_key(projection(candidate)) for candidate in candidates}
        if len(values) > 1:
            validation[field_name] = None
            if field_name == "source_contract_ref":
                validation["source_contract_id"] = None
    return validation


def _normalize_candidate_groups(
    candidates: Sequence[ProductionDataContractCandidate],
) -> tuple[ProductionDataContractCandidate, ...]:
    """Collapse exact candidates and retain same-identity disagreements as conflicts."""

    grouped: dict[str, dict[str, ProductionDataContractCandidate]] = {}
    for candidate in candidates:
        grouped.setdefault(candidate.candidate_ref, {}).setdefault(
            _candidate_content_key(candidate), candidate
        )

    normalized: list[ProductionDataContractCandidate] = []
    for candidate_ref in sorted(grouped):
        variants = grouped[candidate_ref]
        content_keys = sorted(variants)
        records = [variants[key] for key in content_keys]
        if len(records) == 1:
            normalized.append(records[0])
            continue

        representative = records[0]
        common_facets = set(records[0].present_facets)
        for item in records[1:]:
            common_facets.intersection_update(item.present_facets)
        common_refs = {
            facet: records[0].facet_refs[facet]
            for facet in sorted(common_facets)
            if all(
                facet in item.facet_refs
                and _stable_json_content_key(item.facet_refs[facet])
                == _stable_json_content_key(records[0].facet_refs[facet])
                for item in records
            )
        }
        common_integrity = records[0].artifact_integrity
        if any(
            _stable_json_content_key(item.artifact_integrity)
            != _stable_json_content_key(common_integrity)
            for item in records[1:]
        ):
            common_integrity = {
                "status": "failed",
                "reason_code": "source_candidate_conflict",
            }
        normalized.append(
            replace(
                representative,
                present_facets=tuple(sorted(common_refs)),
                facet_refs=common_refs,
                artifact_integrity=dict(common_integrity),
                contract_id=(
                    representative.contract_id
                    if all(item.contract_id == representative.contract_id for item in records)
                    else None
                ),
                source_binding_id=(
                    representative.source_binding_id
                    if all(
                        item.source_binding_id == representative.source_binding_id
                        for item in records
                    )
                    else None
                ),
                source_contract_ref=(
                    representative.source_contract_ref
                    if all(
                        item.source_contract_ref == representative.source_contract_ref
                        for item in records
                    )
                    else None
                ),
                source_contract_validation=_candidate_conflict_validation(records),
                _verified_source_contract=None,
            )
        )
    return tuple(normalized)


def _candidate_conflict_finding(
    *,
    requirement: Mapping[str, Any],
    expected_family: str,
    required_facets: Sequence[str],
    scope_contexts: Sequence[Mapping[str, Any]],
    candidates: Sequence[ProductionDataContractCandidate],
) -> dict[str, Any]:
    conflict_items = [
        conflict
        for candidate in candidates
        if (conflict := _candidate_identity_conflict(candidate)) is not None
    ]
    if not candidates or not conflict_items:
        raise ValueError("source_candidate_conflict_record_missing")
    conflict_items.sort(key=_stable_json_content_key)
    candidate_refs = sorted(
        {
            str(item)
            for conflict in conflict_items
            for item in conflict.get("candidate_refs", ())
            if str(item).strip()
        }
    )
    present = set(candidates[0].present_facets)
    for candidate in candidates[1:]:
        present.intersection_update(candidate.present_facets)
    common_refs = {
        facet: candidates[0].facet_refs[facet]
        for facet in sorted(present)
        if all(
            facet in candidate.facet_refs
            and _stable_json_content_key(candidate.facet_refs[facet])
            == _stable_json_content_key(candidates[0].facet_refs[facet])
            for candidate in candidates
        )
    }
    present = set(common_refs)
    missing_facets = sorted((set(required_facets) | set(QUALITY_REQUIRED_FACETS)) - present)
    validation = _aggregate_candidate_conflict_validation(candidates, conflict_items)
    artifact_integrities = {
        _stable_json_content_key(candidate.artifact_integrity): dict(candidate.artifact_integrity)
        for candidate in candidates
    }
    artifact_integrity: dict[str, Any]
    if len(artifact_integrities) == 1:
        artifact_integrity = next(iter(artifact_integrities.values()))
    else:
        artifact_integrity = {
            "status": "contested",
            "reason_code": "source_candidate_conflict",
            "candidate_artifact_integrities": [
                artifact_integrities[key] for key in sorted(artifact_integrities)
            ],
        }
    source_contract_refs = {candidate.source_contract_ref for candidate in candidates}
    contract_ids = {candidate.contract_id for candidate in candidates}
    source_binding_ids = {candidate.source_binding_id for candidate in candidates}
    bundle_roles = {candidate.bundle_role for candidate in candidates}
    return {
        "requirement_id": requirement.get("requirement_id"),
        "data_requirement_id": requirement.get("data_requirement_id")
        or requirement.get("requirement_id"),
        "domain": "data",
        "expected_family": expected_family,
        "candidate_ref": candidate_refs[0] if len(candidate_refs) == 1 else None,
        "candidate_refs": candidate_refs,
        "status": "failed",
        "binding_status": "rejected",
        "blocker_code": "source_contract_conflict",
        "missing_facets": missing_facets,
        "source_contract_scope_contexts": list(scope_contexts),
        "present_facets": sorted(present),
        "facet_refs": {str(key): _json_like(value) for key, value in common_refs.items()},
        "source_family": candidates[0].source_family,
        "bundle_role": next(iter(bundle_roles)) if len(bundle_roles) == 1 else None,
        "contract_id": next(iter(contract_ids)) if len(contract_ids) == 1 else None,
        "source_binding_id": (
            next(iter(source_binding_ids)) if len(source_binding_ids) == 1 else None
        ),
        "source_contract_ref": (
            next(iter(source_contract_refs)) if len(source_contract_refs) == 1 else None
        ),
        "source_contract_validation": validation,
        "artifact_integrity": artifact_integrity,
        "selected_refs": [],
        "rejected_refs": candidate_refs,
        "candidate_identity_conflicts": conflict_items,
        "limitation_refs": [],
        "openlineage_facets": {},
        "claim_bindability_status": "blocked",
        "claim_bound_limitations": [],
    }


def _aggregate_candidate_conflict_validation(
    candidates: Sequence[ProductionDataContractCandidate],
    conflicts: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Combine all contested candidate evidence without choosing one source."""

    candidate_refs = sorted(
        {
            str(item)
            for conflict in conflicts
            for item in conflict.get("candidate_refs", ())
            if str(item).strip()
        }
    )
    records = sorted(
        (
            dict(record)
            for conflict in conflicts
            for record in conflict.get("records", ())
            if isinstance(record, Mapping)
        ),
        key=_stable_json_content_key,
    )
    reason_codes = sorted(
        {
            str(reason)
            for conflict in conflicts
            for reason in conflict.get("reason_codes", ())
            if str(reason).strip()
        }
    )
    source_identities = {
        _stable_json_content_key(conflict["source_identity"]): dict(conflict["source_identity"])
        for conflict in conflicts
        if isinstance(conflict.get("source_identity"), Mapping)
    }
    ordered_source_identities = [source_identities[key] for key in sorted(source_identities)]
    aggregate_conflict = {
        "status": "contested",
        "review_action": "review_required",
        "reason_code": "source_candidate_conflict",
        "reason_codes": reason_codes or ["source_candidate_content_conflict"],
        "candidate_refs": candidate_refs,
        "source_identity": ordered_source_identities[0]
        if len(ordered_source_identities) == 1
        else None,
        "source_identities": ordered_source_identities,
        "records": records,
        "conflicts": [dict(conflict) for conflict in conflicts],
    }
    validation = dict(candidates[0].source_contract_validation)
    validation.pop("scope_applicability", None)
    validation.update(
        {
            "status": "blocked",
            "reason_code": "source_contract_conflict",
            "candidate_identity_conflict": aggregate_conflict,
        }
    )
    evidence: dict[str, Mapping[str, Any]] = {}
    for candidate in candidates:
        rows = candidate.source_contract_validation.get("source_contract_evidence")
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes, bytearray)):
            continue
        for row in rows:
            if isinstance(row, Mapping):
                evidence[_stable_json_content_key(row)] = row
    if evidence:
        validation["source_contract_evidence"] = [evidence[key] for key in sorted(evidence)]

    for field_name, projection in (
        ("source_contract_ref", lambda item: item.source_contract_ref),
        (
            "source_contract_id",
            lambda item: item.source_contract_validation.get("source_contract_id"),
        ),
        (
            "source_contract_version",
            lambda item: item.source_contract_validation.get("source_contract_version"),
        ),
        (
            "source_contract_status",
            lambda item: item.source_contract_validation.get("source_contract_status"),
        ),
        ("content_hash", lambda item: item.source_contract_validation.get("content_hash")),
        (
            "computed_content_hash",
            lambda item: item.source_contract_validation.get("computed_content_hash"),
        ),
        (
            "content_hash_status",
            lambda item: item.source_contract_validation.get("content_hash_status"),
        ),
    ):
        values = {_stable_json_content_key(projection(candidate)) for candidate in candidates}
        if len(values) > 1:
            validation[field_name] = None
    return validation


def _best_candidate(
    candidates: Sequence[ProductionDataContractCandidate],
    required_facets: Sequence[str],
    *,
    scope_contexts: Sequence[Mapping[str, Any]],
) -> ProductionDataContractCandidate:
    """Choose by admissible completeness, then a stable content-bound tie break."""

    expected = set(required_facets) | set(QUALITY_REQUIRED_FACETS)

    def selection_key(candidate: ProductionDataContractCandidate) -> tuple[object, ...]:
        present = set(candidate.present_facets)
        validation = candidate.source_contract_validation
        validation_passes = _to_trimmed_text(validation.get("status")).casefold() == "pass"
        scope_passes = False
        if validation_passes:
            applicability = _validate_requirement_scope_contexts(
                validation,
                scope_contexts,
                candidate._verified_source_contract,
            )
            scope_passes = _to_trimmed_text(applicability.get("status")).casefold() == "pass"
        binding_identity_passes = bool(candidate.contract_id and candidate.source_binding_id)
        complete = expected <= present
        eligible = validation_passes and scope_passes and binding_identity_passes
        return (
            0 if eligible else 1,
            0 if complete else 1,
            -len(expected & present),
            candidate.candidate_ref.casefold(),
            candidate.candidate_ref,
            _candidate_content_key(candidate),
        )

    return min(candidates, key=selection_key)


def _claim_bindability_status(
    *,
    status: str,
    missing_facets: Sequence[str],
    limitations: Sequence[Mapping[str, Any]],
) -> str:
    if status == "satisfied":
        return "claim_bound"
    non_quality_missing = set(missing_facets) - set(QUALITY_BOUND_FACETS)
    if non_quality_missing:
        return "blocked"
    if limitations:
        return "degraded"
    return "blocked"


def _has_fail_limitation(limitations: Sequence[Mapping[str, Any]]) -> bool:
    return any(str(item.get("severity") or "").casefold() == "fail" for item in limitations)


def _diagnostic_status(value: object) -> str | None:
    if isinstance(value, Mapping):
        status = _to_trimmed_text(value.get("status") or value.get("severity"))
        if status.casefold() in _STATUS_FAIL_VALUES:
            return "fail"
        if status.casefold() in _STATUS_WARN_VALUES:
            return "warn"
        for key in ("max_missing_rate", "missing_rate", "max_outlier_ratio", "outlier_ratio"):
            numeric = _float(value.get(key))
            if numeric is not None and numeric > 0.1:
                return "fail"
    return None


def _dedupe_limitations(limitations: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for item in limitations:
        deduped[(str(item.get("code")), str(item.get("facet")))] = item
    return list(deduped.values())


def _explicit_limitation_ref(
    candidate: ProductionDataContractCandidate,
    facet: str,
) -> str | None:
    rows = (candidate.raw_contract, candidate.raw_source_binding)
    for row in rows:
        for key in (
            f"{facet}_limitation_ref",
            "limitation_ref",
            "degrade_reason_ref",
        ):
            value = _to_trimmed_text(row.get(key))
            if value:
                return value
        diagnostic = row.get("missingness" if facet == "missingness_refs" else "outlier_profile")
        if isinstance(diagnostic, Mapping):
            value = _to_trimmed_text(
                diagnostic.get("limitation_ref") or diagnostic.get("degrade_reason_ref")
            )
            if value:
                return value
    return None


def _source_contract_ref(value: object) -> str | None:
    """Return the first source-contract reference from a facet-like value."""

    if isinstance(value, str):
        text = _to_trimmed_text(value)
        return text or None
    if isinstance(value, Mapping):
        for key in (
            "source_contract_id",
            "source_contract_ref",
            "id",
            "ref",
            "artifact_ref",
            "content_hash",
        ):
            text = _to_trimmed_text(value.get(key))
            if text:
                return text
        return None
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for item in value:
            text = _source_contract_ref(item)
            if text:
                return text
    return None


def _validate_source_contract_ref(
    *,
    source_contract_ref: str | None,
    rows: Sequence[Mapping[str, Any]],
    source_contracts: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any]:
    if not source_contract_ref:
        return _source_contract_missing_validation(None)

    external = source_contracts.get(source_contract_ref)
    records = _source_contract_records(external, provenance="bundle")
    records.extend(
        record
        for record in _embedded_source_contracts(
            source_contract_ref=source_contract_ref,
            rows=rows,
        )
    )
    unique_records = _unique_source_contract_records(records)
    if not unique_records:
        return _source_contract_missing_validation(
            source_contract_ref,
            reason_code="source_contract_record_missing",
        )

    evidence = [_source_contract_evidence(record) for record in unique_records]
    base = {
        "source_contract_id": source_contract_ref,
        "source_contract_ref": source_contract_ref,
        "source_contract_version": None,
        "source_contract_status": None,
        "content_hash": None,
        "source_contract_evidence": evidence,
    }
    if len(unique_records) > 1:
        return {
            **base,
            "status": "blocked",
            "reason_code": "source_contract_conflict",
        }

    source_contract = unique_records[0]
    version = source_contract.get("version")
    status = source_contract.get("status")
    content_hash = source_contract.get("content_hash")
    validation = {
        **base,
        "source_contract_version": version,
        "source_contract_status": status,
        "content_hash": content_hash,
        "computed_content_hash": source_contract.get("computed_content_hash"),
        "content_hash_status": source_contract.get("content_hash_status"),
    }
    issues = source_contract.get("issues")
    if isinstance(issues, Sequence) and not isinstance(issues, (str, bytes, bytearray)) and issues:
        return {
            **validation,
            "status": "blocked",
            "reason_code": str(issues[0]),
        }
    if not version:
        return {
            **validation,
            "status": "blocked",
            "reason_code": "source_contract_version_missing",
        }
    if source_contract.get("content_hash_status") == "missing":
        return {
            **validation,
            "status": "blocked",
            "reason_code": "source_contract_content_hash_missing",
        }
    if source_contract.get("content_hash_status") == "unavailable":
        return {
            **validation,
            "status": "blocked",
            "reason_code": "source_contract_content_unavailable",
        }
    if source_contract.get("content_hash_status") != "verified":
        return {
            **validation,
            "status": "blocked",
            "reason_code": "source_contract_content_hash_mismatch",
        }
    if not status:
        return {
            **validation,
            "status": "blocked",
            "reason_code": "source_contract_status_missing",
        }
    if status != "active":
        return {
            **validation,
            "status": "blocked",
            "reason_code": "source_contract_not_active",
        }
    contract_payload = source_contract.get("contract_payload")
    if not isinstance(contract_payload, Mapping):
        return {
            **validation,
            "status": "blocked",
            "reason_code": "source_contract_content_unavailable",
        }
    try:
        verified_source_contract = _validate_source_contract_model(contract_payload)
    except (TypeError, ValueError, RecursionError):
        return {
            **validation,
            "status": "blocked",
            "reason_code": "source_contract_schema_invalid",
        }
    if (
        verified_source_contract.id != source_contract_ref
        or verified_source_contract.version != version
        or verified_source_contract.status != status
        or verified_source_contract.content_hash != content_hash
        or verified_source_contract.content_hash != source_contract.get("computed_content_hash")
    ):
        return {
            **validation,
            "status": "blocked",
            "reason_code": "source_contract_content_hash_mismatch",
        }
    # Keep the validated model in the internal in-process handoff only; reports
    # retain the narrow evidence projection and never serialize connection data.
    return {
        **validation,
        "status": "pass",
        "scope_applicability": {
            "purpose": {
                "status": "not_established",
                "reason_code": "source_contract_use_purpose_not_bound",
            },
            "term": {
                "status": "not_established",
                "reason_code": "source_contract_decision_time_missing",
            },
        },
        "_verified_source_contract_model": verified_source_contract,
    }


def _source_contract_records(
    source_contract: Mapping[str, Any] | None,
    *,
    provenance: str,
) -> list[Mapping[str, Any]]:
    if source_contract is None:
        return []
    records = source_contract.get("records")
    related = source_contract.get("scope_conflict_records")
    normalized_records: list[Mapping[str, Any]] = []
    for collection in (records, related):
        if isinstance(collection, Sequence) and not isinstance(collection, (str, bytes, bytearray)):
            normalized_records.extend(
                {**record, "provenance": provenance}
                for record in collection
                if isinstance(record, Mapping)
            )
    if normalized_records:
        return normalized_records
    return [{**source_contract, "provenance": provenance}]


def _source_contract_missing_validation(
    source_contract_ref: str | None,
    *,
    reason_code: str = "source_contract_ref_missing",
) -> Mapping[str, Any]:
    return {
        "status": "missing",
        "source_contract_id": source_contract_ref,
        "source_contract_ref": source_contract_ref,
        "source_contract_version": None,
        "source_contract_status": None,
        "content_hash": None,
        "reason_code": reason_code,
    }


def _embedded_source_contracts(
    *,
    source_contract_ref: str,
    rows: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    embedded: list[Mapping[str, Any]] = []
    for row in rows:
        for key in ("source_contract", "source_contract_v2"):
            value = row.get(key)
            if not isinstance(value, Mapping):
                continue
            normalized = _normalize_source_contract_record(value)
            if normalized and normalized.get("id") == source_contract_ref:
                embedded.append({**normalized, "provenance": "embedded"})
    return embedded


def _source_contract_blocker_code(validation: Mapping[str, Any]) -> str | None:
    status = _to_trimmed_text(validation.get("status")).casefold()
    reason_code = _to_trimmed_text(validation.get("reason_code"))
    if status == "pass":
        return None
    blocking_reasons = {
        "source_contract_not_active",
        "source_contract_artifact_unverified",
        "source_contract_conflict",
        "source_contract_identity_mismatch",
        "source_contract_version_mismatch",
        "source_contract_status_mismatch",
        "source_contract_status_missing",
        "source_contract_version_missing",
        "source_contract_content_hash_declaration_mismatch",
        "source_contract_content_hash_invalid",
        "source_contract_content_hash_missing",
        "source_contract_content_hash_mismatch",
        "source_contract_content_unavailable",
        "source_contract_schema_invalid",
        "source_binding_identity_missing",
        "data_contract_identity_missing",
    }
    if reason_code in blocking_reasons:
        return reason_code
    if reason_code:
        return "source_contract_missing"
    return None


def _openlineage_facets(
    candidate: ProductionDataContractCandidate,
    *,
    source_contract_validation: Mapping[str, Any],
) -> dict[str, Any]:
    facets = candidate.facet_refs
    return {
        "dataset": {
            "namespace": "fabric.production_data",
            "name": candidate.source_family,
            "facets": {
                "sourceContract": {
                    "sourceContractId": candidate.source_contract_ref,
                    "version": source_contract_validation.get("source_contract_version"),
                    "status": source_contract_validation.get("source_contract_status"),
                    "contentHash": source_contract_validation.get("content_hash"),
                },
                "schema": {
                    "schemaRef": _first_ref(facets.get("schema_ref")),
                    "fieldRefs": _refs(facets.get("field_refs")),
                    "unitRefs": _refs(facets.get("unit_refs")),
                },
                "dataQuality": {
                    "qualityRefs": _refs(facets.get("quality_refs")),
                    "qualityAssertionRefs": _refs(facets.get("quality_assertion_refs")),
                    "missingnessRefs": _refs(facets.get("missingness_refs")),
                    "outlierRefs": _refs(facets.get("outlier_refs")),
                    "constructValidityRefs": _refs(facets.get("construct_validity_refs")),
                },
                "freshness": {
                    "freshnessRef": _first_ref(facets.get("freshness_ref")),
                    "recencyRef": _first_ref(facets.get("recency_ref")),
                },
                "lineage": {
                    "lineageRefs": _refs(facets.get("lineage_refs")),
                    "transformationRefs": _refs(facets.get("transformation_refs")),
                    "datasetIdentity": _first_ref(facets.get("dataset_identity")),
                },
                "admissibility": {
                    "sourceFamily": candidate.source_family,
                    "sourceRights": _first_ref(facets.get("source_rights")),
                    "claimBindabilityRefs": _refs(facets.get("claim_bindability_refs")),
                },
            },
        }
    }


def _first_ref(value: object) -> str | None:
    refs = _refs(value)
    return refs[0] if refs else None


def _refs(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = _to_trimmed_text(value)
        return [text] if text else []
    if isinstance(value, Mapping):
        for key in (
            "ref",
            "id",
            "artifact_ref",
            "artifact_id",
            "source_contract_id",
            "source_contract_ref",
        ):
            text = _to_trimmed_text(value.get(key))
            if text:
                return [text]
        return [text for text in (_to_trimmed_text(item) for item in value.values()) if text]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        refs: list[str] = []
        for item in value:
            refs.extend(_refs(item))
        return list(dict.fromkeys(refs))
    text = _to_trimmed_text(value)
    return [text] if text else []


def _facet_ref(
    *,
    root: Path,
    rows: Sequence[Mapping[str, Any]],
    facet: str,
) -> object | None:
    for alias in _FACET_ALIASES[facet]:
        for row in rows:
            value = _deep_get(row, alias)
            if alias.endswith("_path"):
                if _path_alias_exists(root=root, alias=alias, value=value):
                    return value
                continue
            if _present(value):
                return value
    return None


def _path_alias_exists(*, root: Path, alias: str, value: object) -> bool:
    if not alias.endswith("_path") or not isinstance(value, str) or not value.strip():
        return False
    return _regular_file(root=root, candidate=root / value) is not None


def _source_family(row: Mapping[str, Any]) -> str:
    for key in (
        "scenario_source_family",
        "source_family",
        "data_source_family",
        "source_family_id",
        "family",
        "dataset_family",
    ):
        value = _to_trimmed_text(row.get(key))
        if value:
            return value
    return ""


def _contract_id(row: Mapping[str, Any]) -> str | None:
    for key in ("contract_id", "data_contract_id", "metric_id", "metric_ref", "id"):
        value = _to_trimmed_text(row.get(key))
        if value:
            return value
    return None


def _binding_id(row: Mapping[str, Any]) -> str | None:
    for key in ("binding_id", "source_binding_id", "id"):
        value = _to_trimmed_text(row.get(key))
        if value:
            return value
    connector = _to_trimmed_text(row.get("connector_id"))
    dataset = _to_trimmed_text(row.get("dataset_id"))
    if connector and dataset:
        return f"{connector}:{dataset}"
    return None


def _required_files_available(root: Path, bundle: Mapping[str, Any]) -> bool:
    """Require every declared bundle directory and every required regular file."""

    required = bundle.get("required_files", [])
    if not isinstance(required, list):
        return False
    declared_paths = _bundle_path_values(bundle)
    if declared_paths is None:
        return False
    if not declared_paths:
        return False
    directories = [_contained_directory(root=root, candidate=root / raw) for raw in declared_paths]
    if any(directory is None for directory in directories):
        return False
    if not required:
        return True
    directory = directories[0]
    if directory is None:
        return False
    return all(
        relative_input_path(name) is not None
        and _regular_file(root=directory, candidate=directory / name) is not None
        for name in required
    )


def _bundle_path_values(bundle: Mapping[str, Any]) -> tuple[str, ...] | None:
    """Return all explicitly declared bundle paths, or None for malformed selectors."""

    keys = ("path", "component_path")
    declared = [key for key in keys if key in bundle]
    values: list[str] = []
    for key in declared:
        value = bundle.get(key)
        if not isinstance(value, str) or not value.strip():
            return None
        values.append(value.strip())
    return tuple(values)


def _bundle_directory(root: Path, bundle: Mapping[str, Any]) -> Path | None:
    """Resolve the primary declared bundle directory after validating every alias."""

    values = _bundle_path_values(bundle)
    if not values:
        return None
    directories = [_contained_directory(root=root, candidate=root / raw) for raw in values]
    if any(directory is None for directory in directories):
        return None
    return directories[0]


def _source_contracts_path(
    *,
    root: Path,
    curated_root: Path | None,
    bundles: Mapping[str, Mapping[str, Any]],
) -> Path | None:
    """Resolve only the curated bundle's source-contract selector."""

    _, curated_bundle = _curated_bundle(bundles)
    selector_keys = (
        "source_contracts_v2_path",
        "source_contracts_path",
        "source_contract_snapshot_path",
    )
    declared = [key for key in selector_keys if key in curated_bundle]
    if declared:
        values = [curated_bundle.get(key) for key in declared]
        if (
            any(not isinstance(value, str) or not value.strip() for value in values)
            or len({str(value).strip() for value in values}) != 1
        ):
            return None
        return _regular_file(root=root, candidate=root / str(values[0]).strip())
    if curated_root is not None:
        path = curated_root / "source_contracts_v2.json"
        if path.exists() or path.is_symlink():
            return _regular_file(root=root, candidate=path)
    return _regular_file(root=root, candidate=root / "source_contracts_v2.json")


def _bundle_artifact_integrity(
    *,
    root: Path,
    bundle: Mapping[str, Any],
    bundle_directory: Path | None,
    selected_artifacts: Mapping[str, tuple[Path, _MappingRead]],
) -> dict[str, Any]:
    """Check declared digests for parsed JSON and small required metadata only."""

    raw_checksums = bundle.get("artifact_checksums")
    checksums_invalid = raw_checksums is not None and not isinstance(raw_checksums, Mapping)
    checksums: Mapping[Any, Any] = raw_checksums if isinstance(raw_checksums, Mapping) else {}
    records: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    selected_path_keys: set[str] = set()
    for label, (path, result) in selected_artifacts.items():
        resolved_key = _path_key(path)
        selected_path_keys.add(resolved_key)
        if result.error is not None:
            failures.append(
                {"code": "artifact_read_failed", "artifact": label, "reason": result.error}
            )
        records.append(
            {
                "artifact": label,
                "path": str(path),
                "observed_sha256": result.sha256,
                "size_bytes": result.size_bytes,
                "metadata_read": True,
            }
        )
    required = bundle.get("required_files", [])
    if isinstance(required, list) and bundle_directory is not None:
        for name in required:
            if relative_input_path(name) is None:
                continue
            path = _regular_file(
                root=bundle_directory,
                candidate=bundle_directory / name,
            )
            if path is None or _path_key(path) in selected_path_keys:
                continue
            try:
                size_bytes = path.stat().st_size
            except OSError:
                size_bytes = None
            is_small_metadata = (
                path.suffix.casefold() in _SMALL_METADATA_SUFFIXES
                and size_bytes is not None
                and size_bytes <= _MAX_SMALL_METADATA_BYTES
            )
            records.append(
                {
                    "artifact": name,
                    "path": str(path),
                    "observed_sha256": None,
                    "size_bytes": size_bytes,
                    "metadata_read": is_small_metadata,
                }
            )

    verified: list[str] = []
    unverified: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    if checksums_invalid:
        failures.append(
            {
                "code": "artifact_checksums_invalid",
                "message": "Bundle artifact_checksums must be a path-to-SHA-256 mapping.",
            }
        )

    # Resolve aliases once. Unsafe or duplicate entries must not look undeclared.
    declarations: dict[str, list[tuple[str, Any]]] = {}
    for key, value in checksums.items():
        candidate = (
            bundle_checksum_path(root, bundle_directory, key)
            if bundle_directory is not None
            else None
        )
        if (
            candidate is None
            or bundle_directory is None
            or contained_path(bundle_directory, candidate) is None
        ):
            failures.append({"code": "artifact_checksum_path_invalid", "checksum_key": str(key)})
            continue
        entries = declarations.setdefault(_path_key(candidate), [])
        if entries:
            failures.append({"code": "artifact_checksum_path_duplicate", "checksum_key": str(key)})
        entries.append((str(key), value))

    for record in records:
        path = Path(str(record["path"]))
        matches = declarations.get(_path_key(path), [])
        if not matches:
            unverified.append(
                {
                    "artifact": record["artifact"],
                    "code": "artifact_digest_not_declared",
                }
            )
            artifacts.append(
                {
                    **record,
                    "declared_sha256": None,
                    "status": "unverified",
                }
            )
            continue

        observed_digest = record["observed_sha256"]
        size_bytes = record["size_bytes"]
        can_hash = bool(record["metadata_read"])
        if observed_digest is None and can_hash:
            try:
                size_bytes, observed_digest = hash_regular_file(path)
            except (OSError, ValueError):
                observed_digest = None
        if observed_digest is None:
            failures.append(
                {
                    "code": "artifact_digest_unverified",
                    "artifact": record["artifact"],
                }
            )
            artifacts.append(
                {
                    **record,
                    "size_bytes": size_bytes,
                    "declared_sha256": [str(value) for _, value in matches],
                    "observed_sha256": None,
                    "status": "unverified_declared_digest",
                }
            )
            continue

        artifact_ok = True
        declared_values: list[str | None] = []
        for key, raw_digest in matches:
            expected_digest = normalized_sha256(raw_digest)
            declared_values.append(expected_digest)
            if expected_digest is None:
                artifact_ok = False
                failures.append(
                    {
                        "code": "artifact_checksum_invalid",
                        "artifact": record["artifact"],
                        "checksum_key": key,
                    }
                )
            elif expected_digest != observed_digest:
                artifact_ok = False
                failures.append(
                    {
                        "code": "artifact_checksum_mismatch",
                        "artifact": record["artifact"],
                        "checksum_key": key,
                        "expected_sha256": expected_digest,
                        "observed_sha256": observed_digest,
                    }
                )
        status = "verified" if artifact_ok else "mismatch"
        if artifact_ok:
            verified.append(str(record["artifact"]))
        artifacts.append(
            {
                **record,
                "size_bytes": size_bytes,
                "declared_sha256": declared_values,
                "observed_sha256": observed_digest,
                "status": status,
            }
        )

    if failures:
        status = "failed"
    elif not records:
        status = "not_applicable"
    elif unverified:
        status = "partial" if verified else "not_declared"
    else:
        status = "verified"
    limitations = list(unverified)
    if status == "failed":
        limitations.extend(failures)
    return {
        "status": status,
        "authority_eligible": False,
        "verified_artifacts": verified,
        "unverified_artifacts": unverified,
        "failures": failures,
        "limitations": limitations,
        "artifacts": artifacts,
    }


def _path_key(path: Path) -> str:
    try:
        return str(path.resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        return str(path.absolute())


def _curated_bundle(
    bundles: Mapping[str, Mapping[str, Any]],
) -> tuple[str | None, Mapping[str, Any]]:
    """Find the manifest bundle that owns the curated catalog."""

    if "curated" in bundles:
        return "curated", bundles["curated"]
    for role, bundle in bundles.items():
        role_text = str(role).casefold()
        bundle_role = _to_trimmed_text(bundle.get("role")).casefold()
        path_text = _to_trimmed_text(bundle.get("path")).casefold()
        if "curated" in {role_text, bundle_role} or "curated" in path_text:
            return str(role), bundle
    return None, {}


def _source_contract_record_key(record: Mapping[str, Any]) -> tuple[str, ...]:
    issues = record.get("issues")
    issue_values = (
        tuple(str(issue) for issue in issues)
        if isinstance(issues, Sequence) and not isinstance(issues, (str, bytes, bytearray))
        else ()
    )
    return (
        _to_trimmed_text(record.get("id")),
        _to_trimmed_text(record.get("version")),
        _to_trimmed_text(record.get("status")),
        _to_trimmed_text(record.get("content_hash")),
        _to_trimmed_text(record.get("computed_content_hash")),
        _to_trimmed_text(record.get("content_hash_status")),
        _to_trimmed_text(record.get("invalid_record_sha256")),
        *issue_values,
    )


def _unique_source_contract_records(
    records: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    unique: dict[tuple[str, ...], dict[str, Any]] = {}
    for record in records:
        key = _source_contract_record_key(record)
        existing = unique.get(key)
        if existing is None:
            normalized = dict(record)
            provenance = record.get("provenance")
            normalized["provenance"] = {str(provenance)} if provenance else set()
            unique[key] = normalized
            continue
        provenance = record.get("provenance")
        if provenance:
            sources = existing.get("provenance")
            if not isinstance(sources, set):
                sources = set()
                existing["provenance"] = sources
            sources.add(str(provenance))
    ordered = []
    for key in sorted(unique):
        record = unique[key]
        record["provenance"] = tuple(sorted(record["provenance"]))
        ordered.append(record)
    return ordered


def _source_contract_scope_key(record: Mapping[str, Any]) -> tuple[str, ...] | None:
    contract = record.get("contract_payload")
    if not isinstance(contract, Mapping):
        return None
    source = contract.get("source")
    terms = contract.get("terms")
    if not isinstance(source, Mapping) or not isinstance(terms, Mapping):
        return None

    identity = tuple(
        _to_trimmed_text(source.get(field))
        for field in ("connector_id", "dataset_pattern", "profile_id")
    )
    version = _to_trimmed_text(record.get("version"))
    if not version or any(not field for field in identity):
        return None

    def values(field: str) -> str:
        raw = terms.get(field)
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
            return "[]"
        return json.dumps(
            sorted({_to_trimmed_text(value) for value in raw if _to_trimmed_text(value)}),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    deprecation = contract.get("deprecation")
    if not isinstance(deprecation, Mapping):
        deprecation = {}
    return (
        *identity,
        version,
        values("allowed_uses"),
        values("disallowed_uses"),
        _to_trimmed_text(deprecation.get("deprecated_at")),
        _to_trimmed_text(deprecation.get("sunset_at")),
    )


def _source_contract_evidence(record: Mapping[str, Any]) -> dict[str, Any]:
    provenance = record.get("provenance")
    issues = record.get("issues")
    contract = record.get("contract_payload")
    contract_is_validated = isinstance(contract, Mapping)
    if not contract_is_validated:
        raw_record = record.get("raw")
        if isinstance(raw_record, Mapping):
            raw_contract = raw_record.get("contract")
            contract = raw_contract if isinstance(raw_contract, Mapping) else raw_record
    terms = contract.get("terms") if isinstance(contract, Mapping) else None
    deprecation = contract.get("deprecation") if isinstance(contract, Mapping) else None
    if not isinstance(terms, Mapping):
        terms = {}
    if not isinstance(deprecation, Mapping):
        deprecation = {}
    return {
        "source_contract_id": record.get("id"),
        "version": record.get("version"),
        "status": record.get("status"),
        "content_hash": record.get("content_hash"),
        "computed_content_hash": record.get("computed_content_hash"),
        "content_hash_status": record.get("content_hash_status"),
        "schema_status": record.get("schema_status"),
        "invalid_record_sha256": record.get("invalid_record_sha256"),
        "terms": {
            "allowed_uses": _source_contract_text_values(terms.get("allowed_uses")),
            "disallowed_uses": _source_contract_text_values(terms.get("disallowed_uses")),
            "terms_url": _to_trimmed_text(terms.get("terms_url")) or None,
            "attribution_required": terms.get("attribution_required")
            if isinstance(terms.get("attribution_required"), bool)
            else None,
        },
        "deprecation": {
            "deprecated_at": _to_trimmed_text(deprecation.get("deprecated_at")) or None,
            "sunset_at": _to_trimmed_text(deprecation.get("sunset_at")) or None,
            "replacement_contract_id": _to_trimmed_text(deprecation.get("replacement_contract_id"))
            or None,
        },
        "provenance": list(provenance) if isinstance(provenance, Sequence) else [],
        "issues": list(issues) if isinstance(issues, Sequence) else [],
    }


def _source_contract_text_values(value: object) -> list[str] | None:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return None
    return sorted({_to_trimmed_text(item) for item in value if _to_trimmed_text(item)})


def _validate_source_contract_model(payload: Mapping[str, Any]) -> SourceContract:
    """Validate a persisted source contract through its public typed owner."""

    from polisyos.fabric import SourceContract

    return SourceContract.model_validate(payload)


def _source_contract_index(payload: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    normalized_records = []
    for row in _rows(payload, "contracts"):
        normalized = _normalize_source_contract_record(row)
        if normalized:
            normalized_records.append({**normalized, "provenance": "bundle"})

    records_by_scope: dict[tuple[str, ...], list[Mapping[str, Any]]] = {}
    unique_records = _unique_source_contract_records(normalized_records)
    for record in unique_records:
        scope = _source_contract_scope_key(record)
        if scope is not None:
            records_by_scope.setdefault(scope, []).append(record)

    conflicts_by_id: dict[str, dict[tuple[str, ...], Mapping[str, Any]]] = {}
    for scoped_records in records_by_scope.values():
        if len(scoped_records) < 2:
            continue
        conflict_records = _unique_source_contract_records(scoped_records)
        for record in conflict_records:
            source_contract_id = _to_trimmed_text(record.get("id"))
            conflicts = conflicts_by_id.setdefault(source_contract_id, {})
            for conflicting_record in conflict_records:
                conflicts[_source_contract_record_key(conflicting_record)] = conflicting_record

    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for record in unique_records:
        grouped.setdefault(_to_trimmed_text(record.get("id")), []).append(record)
    return {
        source_contract_id: {
            "id": source_contract_id,
            "records": records,
            "scope_conflict_records": [
                conflicts_by_id[source_contract_id][key]
                for key in sorted(conflicts_by_id.get(source_contract_id, {}))
            ],
        }
        for source_contract_id, records in sorted(grouped.items())
    }


def _normalize_source_contract_record(row: Mapping[str, Any]) -> dict[str, Any] | None:
    nested_contract = row.get("contract")
    has_nested_contract = isinstance(nested_contract, Mapping)
    contract = nested_contract if has_nested_contract else row

    def values(source: Mapping[str, Any], keys: Sequence[str]) -> list[str]:
        return [normalized for key in keys if (normalized := _to_trimmed_text(source.get(key)))]

    id_values = values(row, ("source_contract_id", "id"))
    if has_nested_contract:
        id_values.extend(values(contract, ("source_contract_id", "id")))
    source_contract_id = next(iter(id_values), "")
    if not source_contract_id:
        return None

    version_values = values(row, ("version",))
    if has_nested_contract:
        version_values.extend(values(contract, ("version",)))
    status_values = values(row, ("status",))
    if has_nested_contract:
        status_values.extend(values(contract, ("status",)))
    issues: list[str] = []
    if len(set(id_values)) > 1:
        issues.append("source_contract_identity_mismatch")
    if not version_values:
        issues.append("source_contract_version_missing")
    elif len(set(version_values)) > 1:
        issues.append("source_contract_version_mismatch")
    normalized_status_values = [value.casefold() for value in status_values]
    if not normalized_status_values:
        issues.append("source_contract_status_missing")
    elif len(set(normalized_status_values)) > 1:
        issues.append("source_contract_status_mismatch")

    hash_values = [
        source.get("content_hash")
        for source in ((row, contract) if has_nested_contract else (row,))
        if "content_hash" in source and source.get("content_hash") is not None
    ]
    declared_hashes = [normalized_sha256(value) for value in hash_values]
    content_hash_value = declared_hashes[0] if declared_hashes else None
    if any(value is None for value in declared_hashes):
        issues.append("source_contract_content_hash_invalid")
    elif len(set(declared_hashes)) > 1:
        issues.append("source_contract_content_hash_declaration_mismatch")
    if has_nested_contract and "content_hash" in contract:
        issues.append("source_contract_content_hash_invalid")

    contract_payload: dict[str, Any] | None = None
    computed_content_hash: str | None = None
    schema_status = "invalid"
    try:
        source_contract = _validate_source_contract_model(contract)
        contract_payload = source_contract.model_dump(
            mode="json",
            by_alias=True,
            exclude={"created_at"},
        )
        computed_content_hash = source_contract.content_hash
        schema_status = "valid"
        if source_contract.id != source_contract_id:
            issues.append("source_contract_identity_mismatch")
        if status_values and source_contract.status != normalized_status_values[0]:
            issues.append("source_contract_status_mismatch")
    except (TypeError, ValueError, RecursionError):
        issues.append("source_contract_schema_invalid")

    content_hash_status = (
        "missing"
        if not hash_values
        else "unavailable"
        if content_hash_value is None or computed_content_hash is None
        else "verified"
        if content_hash_value == computed_content_hash
        else "mismatch"
    )
    return {
        "id": source_contract_id,
        "version": next(iter(version_values), None),
        "status": next(iter(normalized_status_values), None),
        "content_hash": content_hash_value,
        "computed_content_hash": computed_content_hash,
        "content_hash_status": content_hash_status,
        "schema_status": schema_status,
        # An invalid row has no owner hash. Retain its identity for rejection
        # evidence only, never as a substitute for the verified contract hash.
        "invalid_record_sha256": "sha256:"
        + hashlib.sha256(
            json.dumps(dict(row), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if issues
        else None,
        "contract_payload": contract_payload,
        "issues": tuple(dict.fromkeys(issues)),
        "raw": row,
    }


def _curated_root(
    root: Path,
    bundles: Mapping[str, Mapping[str, Any]],
) -> Path | None:
    _, bundle = _curated_bundle(bundles)
    return _bundle_directory(root, bundle)


def _manifest_bundles(manifest: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    bundles = manifest.get("bundles")
    if not isinstance(bundles, Mapping):
        return {}
    return {str(role): bundle for role, bundle in bundles.items() if isinstance(bundle, Mapping)}


def _regular_file(*, root: Path, candidate: Path | None) -> Path | None:
    if candidate is None:
        return None
    confined = contained_path(root, candidate)
    if confined is None:
        return None
    try:
        return confined if confined.is_file() else None
    except (OSError, RuntimeError):
        return None


def _contained_directory(*, root: Path, candidate: Path) -> Path | None:
    confined = contained_path(root, candidate)
    if confined is None:
        return None
    try:
        return confined if confined.is_dir() else None
    except (OSError, RuntimeError):
        return None


def _load_mapping(*, root: Path, path: Path | None) -> _MappingRead:
    safe_path = _regular_file(root=root, candidate=path)
    if safe_path is None:
        return _MappingRead(payload={}, sha256=None, size_bytes=None, error="unavailable")
    try:
        with safe_path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            raw = stream.read()
            after = os.fstat(stream.fileno())
        current = safe_path.stat()
        identities = (
            file_identity(before),
            file_identity(after),
            file_identity(current),
        )
        if identities[0] != identities[1] or identities[1] != identities[2]:
            return _MappingRead(
                payload={},
                sha256="sha256:" + hashlib.sha256(raw).hexdigest(),
                size_bytes=len(raw),
                error="file_changed_during_read",
            )
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _MappingRead(
                payload={},
                sha256=digest,
                size_bytes=len(raw),
                error="invalid_json",
            )
    except OSError:
        return _MappingRead(payload={}, sha256=None, size_bytes=None, error="unavailable")
    return _MappingRead(
        payload=payload if isinstance(payload, Mapping) else {},
        sha256=digest,
        size_bytes=len(raw),
        error=None if isinstance(payload, Mapping) else "json_not_mapping",
    )


def _rows(payload: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    value = payload.get(key)
    if isinstance(value, list):
        return [item for item in value if isinstance(item, Mapping)]
    if isinstance(value, Mapping):
        rows = []
        for row_id, row in value.items():
            if isinstance(row, Mapping):
                row_payload = dict(row)
                row_payload.setdefault("id", str(row_id))
                rows.append(row_payload)
        return rows
    if key == "requirements" and isinstance(payload, list):
        return [item for item in payload if isinstance(item, Mapping)]
    return []


def _deep_get(row: Mapping[str, Any], path: str) -> object | None:
    value: object = row
    for part in path.split("."):
        if not isinstance(value, Mapping):
            return None
        value = value.get(part)
    return value


def _present(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, Mapping):
        return any(_present(item) for item in value.values())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(_present(item) for item in value)
    return bool(value)


def _to_trimmed_text(value: object) -> str:
    return str(value or "").strip()


def _float(value: object) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _json_like(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _json_like(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_like(item) for item in value]
    return value


def _authority_envelope() -> dict[str, tuple[str, ...] | str]:
    return {
        "authority_role": "producer_authority",
        "provenance_kind": "runtime_emitted",
        "authoritative_for": (
            "source_contract_binding",
            "openlineage_facet_presence",
            "selected_rejected_blocked_contract_bindings",
            "missing_facet_findings",
        ),
        "may_not_use_for": (
            "scenario_family_authority_lookup",
            "scenario_source_family_authority",
            "legal_authority",
            "method_validity",
            "academic_support_strength",
            "participation_representativeness",
            "official_snapshot_identity",
            "closeout_pass_without_data_forge_binding",
        ),
    }


def _safe_ref_component(value: str) -> str:
    return value.replace("/", "_").replace(" ", "_")


__all__ = [
    "PRODUCTION_DATA_CONTRACT_INDEX_SCHEMA_VERSION",
    "SCENARIO_ADMISSIBLE_REQUIRED_FACETS",
    "ProductionDataContractCandidate",
    "ProductionDataContractIndex",
    "SourceContractScopeContext",
]
