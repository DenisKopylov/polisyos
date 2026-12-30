"""Run-cost proportionality ledger contracts for Policy Design Case closeout."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from polisyos.core import artifacts, canon
from polisyos.runtime.quality.performance_budget import (
    _CANARY_PERFORMANCE_BUDGET_ARTIFACT_KIND,
    _CANARY_PERFORMANCE_BUDGET_ARTIFACT_PRODUCER,
    _CANARY_PERFORMANCE_BUDGET_ARTIFACT_SCHEMA,
    _CANARY_PERFORMANCE_BUDGET_OWNER_CASE_INPUT_ROLE,
    validate_canary_performance_budget_payload,
)
from polisyos.runtime.quality.performance_budget import (
    SCHEMA_VERSION as _CANARY_PERFORMANCE_BUDGET_SCHEMA_VERSION,
)
from polisyos.runtime.quality.report_registry import (
    RUNTIME_QUALITY_OWNER_PRODUCER_VERSION,
    runtime_quality_report_owner_contract,
)

RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION = (
    "policyos.runtime.policy_design_case.run_cost_proportionality_ledger.v1"
)
RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION = (
    "policyos.runtime.policy_design_case.run_cost_proportionality_ledger.v2"
)
RUN_COST_PROPORTIONALITY_LEDGER_CONTRACT_ID = (
    "policy_design_case.run_cost_proportionality_ledger.v2"
)
RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND = (
    "runtime.quality.policy_design_run_cost_proportionality_ledger"
)
_RUN_COST_LEGACY_ARTIFACT_SCHEMA = artifacts.SchemaInfo(
    name="polisyos.runtime.PolicyDesignRunCostProportionalityLedger", version="1.0"
)
_RUN_COST_ARTIFACT_SCHEMA = artifacts.SchemaInfo(
    name="polisyos.runtime.PolicyDesignRunCostProportionalityLedger", version="2.0"
)
_RUN_COST_LEGACY_ARTIFACT_PRODUCER = artifacts.ProducerInfo(component=__name__, version="1.0")
_RUN_COST_ARTIFACT_PRODUCER = artifacts.ProducerInfo(component=__name__, version="2.0")
_RUN_COST_ATTEMPT_BINDING_SCHEMA_VERSION = (
    "policyos.runtime.control_job_completed_attempt_binding.v1"
)


@dataclass(frozen=True, slots=True)
class _RunCostSourceArtifactContract:
    """Exact CAS identity required for one selected run-cost source role."""

    artifact_kind: str
    schema_name: str
    schema_version: str
    producer: artifacts.ProducerInfo | None
    payload_schema_version: str | None = None


_POLICY_DESIGN_CASE_SOURCE_CONTRACT = _RunCostSourceArtifactContract(
    artifact_kind="runtime.policy_design_case",
    schema_name="polisyos.runtime.PolicyDesignCase",
    schema_version="1.0",
    producer=artifacts.ProducerInfo(
        component="polisyos.runtime.quality.policy_design_case",
        version=RUNTIME_QUALITY_OWNER_PRODUCER_VERSION,
    ),
)
_CANARY_PERFORMANCE_BUDGET_SOURCE_CONTRACT = _RunCostSourceArtifactContract(
    artifact_kind=_CANARY_PERFORMANCE_BUDGET_ARTIFACT_KIND,
    schema_name=_CANARY_PERFORMANCE_BUDGET_ARTIFACT_SCHEMA.name,
    schema_version=_CANARY_PERFORMANCE_BUDGET_ARTIFACT_SCHEMA.version,
    producer=_CANARY_PERFORMANCE_BUDGET_ARTIFACT_PRODUCER,
    payload_schema_version=_CANARY_PERFORMANCE_BUDGET_SCHEMA_VERSION,
)
_POLICY_DESIGN_CASE_SOURCE_ROLES = frozenset(
    {
        "ledger",
        "scientist_budget",
        "doe_search_budget",
        "evidence_depth_budget",
        "proportionality_evidence",
    }
)
_RUNTIME_QUALITY_SOURCE_REPORTS = {
    "foundry_cost_model": ("foundry_method_report", "foundry_method_report_ref"),
    "provider_cost": ("provider_model_quality_ledger", "provider_model_quality_ledger_ref"),
    "human_review_burden": (
        "human_review_calibration",
        "human_review_calibration_report_ref",
    ),
}

HIGH_COST_LOW_IMPACT_COST_USD = 100.0
HIGH_COST_LOW_IMPACT_ELAPSED_SECONDS = 2 * 60 * 60
HIGH_COST_LOW_IMPACT_REVIEW_HOURS = 2.0
_AUTHORITY_LABEL_KEYS = (
    "effective_execution_profile",
    "authority_level",
    "authority_profile",
    "execution_profile",
    "requested_authority_level",
    "profile",
    "validation_profile",
)
_PUBLIC_IMPACT_LABEL_KEYS = (
    "public_impact",
    "public_impact_class",
    "impact_level",
    "risk_level",
)


@dataclass(frozen=True)
class RunCostProportionalityError(ValueError):
    """Fail-closed run-cost proportionality contract violation."""

    code: str
    message: str
    field: str | None = None

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def _run_cost_source_artifact_contract(
    role: str,
) -> _RunCostSourceArtifactContract | None:
    if role in _POLICY_DESIGN_CASE_SOURCE_ROLES or role.startswith("budget_change:"):
        return _POLICY_DESIGN_CASE_SOURCE_CONTRACT
    if role in {"runtime_performance_budget", "elapsed_time_budget"}:
        return _CANARY_PERFORMANCE_BUDGET_SOURCE_CONTRACT
    owner_binding = _RUNTIME_QUALITY_SOURCE_REPORTS.get(role)
    if owner_binding is None:
        return None
    report_key, ref_key = owner_binding
    owner = runtime_quality_report_owner_contract(report_key, ref_key)
    if owner is None:
        return None
    return _RunCostSourceArtifactContract(
        artifact_kind=owner.artifact_kind,
        schema_name=owner.schema_name,
        schema_version=owner.schema_version,
        producer=artifacts.ProducerInfo(
            component=owner.producer_component,
            version=owner.producer_version,
        ),
    )


def _verify_run_cost_source_manifest_contract(
    role: str,
    ref: artifacts.ArtifactRef,
    manifest: artifacts.ArtifactManifest,
    payload: Mapping[str, Any],
) -> None:
    """Reject a source whose CAS owner identity does not match its semantic role."""
    contract = _run_cost_source_artifact_contract(role)
    schema = (
        artifacts.SchemaInfo(name=contract.schema_name, version=contract.schema_version)
        if contract is not None
        else None
    )
    if (
        contract is None
        or ref.kind != contract.artifact_kind
        or ref.media_type != "application/json"
        or manifest.kind != contract.artifact_kind
        or manifest.media_type != "application/json"
        or manifest.artifact_schema != schema
        or manifest.producer != contract.producer
        or (
            contract.payload_schema_version is not None
            and payload.get("schema_version") != contract.payload_schema_version
        )
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_contract_mismatch",
            f"Selected CAS source for {role!r} does not satisfy its registered artifact contract.",
            f"source_refs.{role}",
        )
    if role in {"runtime_performance_budget", "elapsed_time_budget"}:
        try:
            validated_performance = validate_canary_performance_budget_payload(payload)
        except ValueError as exc:
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_contract_mismatch",
                "Selected performance source does not match the canonical timing contract.",
                f"source_refs.{role}",
            ) from exc
        binding = validated_performance["runtime_binding"]
        expected_inputs = []
        if binding["binding_status"] == "independently_reconciled":
            owner_case_ref = artifacts.ArtifactRef.model_validate(binding["owner_case_ref"])
            expected_inputs = [
                artifacts.input_ref_from_artifact_ref(
                    owner_case_ref,
                    role=_CANARY_PERFORMANCE_BUDGET_OWNER_CASE_INPUT_ROLE,
                )
            ]
        if manifest.inputs != expected_inputs:
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_contract_mismatch",
                "Performance manifest owner input differs from its exact selected case ref.",
                f"source_refs.{role}",
            )


def validate_run_cost_proportionality_ledger(
    record: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate and normalize a run-cost proportionality case record."""

    if not isinstance(record, Mapping):
        raise RunCostProportionalityError(
            "policy_design_run_cost_ledger_invalid",
            "Run-cost proportionality ledger must be a mapping.",
        )

    normalized = dict(record)
    schema_version = _required_text(
        record.get("schema_version"),
        "schema_version",
        "policy_design_run_cost_schema_version_missing",
    )
    if schema_version not in {
        RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION,
        RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION,
    }:
        raise RunCostProportionalityError(
            "policy_design_run_cost_schema_version_invalid",
            "Run-cost proportionality ledger schema version is unsupported.",
            "schema_version",
        )

    normalized["schema_version"] = schema_version
    normalized["contract_id"] = _text(record.get("contract_id")) or (
        RUN_COST_PROPORTIONALITY_LEDGER_CONTRACT_ID
        if schema_version == RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION
        else "policy_design_case.run_cost_proportionality_ledger.v1"
    )
    normalized["ledger_id"] = run_cost_ledger_record_id(record)
    normalized["run_id"] = _required_text(
        record.get("run_id"),
        "run_id",
        "policy_design_run_cost_run_id_missing",
    )
    if _text(record.get("job_id")):
        normalized["job_id"] = str(record["job_id"])

    authority_level = _required_normalized_label_from_values(
        (record.get("authority_level"), record.get("authority_profile")),
        keys=_AUTHORITY_LABEL_KEYS,
        field="authority_level",
        code="policy_design_run_cost_authority_level_missing",
    )
    public_impact = _required_normalized_label_from_values(
        (record.get("public_impact"), record.get("public_impact_class")),
        keys=_PUBLIC_IMPACT_LABEL_KEYS,
        field="public_impact",
        code="policy_design_run_cost_public_impact_missing",
    )
    normalized["authority_level"] = authority_level
    normalized["public_impact"] = public_impact

    total_actual_cost_usd = 0.0
    total_budget_usd = 0.0
    is_v2 = schema_version == RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION
    for field, code in _COMPONENT_FIELDS.items():
        component = _validate_cost_component(
            record.get(field), field=field, code=code, versioned_partial=is_v2
        )
        normalized[field] = component
        total_actual_cost_usd += _component_cost_usd(component)
        total_budget_usd += _component_budget_usd(component)

    if is_v2:
        actual_values = [
            normalized[field]["actual_cost_usd"] for field in _MONETARY_COMPONENT_FIELDS
        ]
        budget_values = [normalized[field]["budget_usd"] for field in _MONETARY_COMPONENT_FIELDS]
        actual_complete = all(value is not None for value in actual_values)
        budget_complete = all(value is not None for value in budget_values)
        total_actual_cost_usd = sum(actual_values) if actual_complete else None
        total_budget_usd = sum(budget_values) if budget_complete else None
        _require_recomputed_total(record, "total_actual_cost_usd", total_actual_cost_usd)
        _require_recomputed_total(record, "total_budget_usd", total_budget_usd)
        actual_status = "recomputed" if actual_complete else "not_established"
        budget_status = "recomputed" if budget_complete else "not_established"
        _require_measurement_status(record, "total_actual_cost_status", actual_status)
        _require_measurement_status(record, "total_budget_status", budget_status)
        coverage_status = _cost_measurement_coverage_status(actual_values, budget_values)
        _require_measurement_status(record, "cost_measurement_status", coverage_status)
        normalized["total_actual_cost_usd"] = total_actual_cost_usd
        normalized["total_budget_usd"] = total_budget_usd
        normalized["total_actual_cost_status"] = actual_status
        normalized["total_budget_status"] = budget_status
        normalized["cost_measurement_status"] = coverage_status
        normalized["elapsed_seconds"] = normalized["elapsed_time_budget"]["actual_seconds"]
        normalized["human_review_hours"] = normalized["human_review_burden"][
            "actual_reviewer_hours"
        ]
    else:
        explicit_total = _optional_float(record.get("total_actual_cost_usd"))
        if explicit_total is not None:
            total_actual_cost_usd = explicit_total
        explicit_budget = _optional_float(record.get("total_budget_usd"))
        if explicit_budget is not None:
            total_budget_usd = explicit_budget
        normalized["total_actual_cost_usd"] = total_actual_cost_usd
        normalized["total_budget_usd"] = total_budget_usd
        normalized["elapsed_seconds"] = _component_seconds(normalized["elapsed_time_budget"])
        normalized["human_review_hours"] = _component_hours(normalized["human_review_burden"])

    blockers = tuple(_valid_blockers_from_record(record))
    normalized["blockers"] = [dict(blocker) for blocker in blockers]
    normalized["evidence_depth_budget"] = _validate_evidence_depth_budget(
        record.get("evidence_depth_budget"),
        authority_level=authority_level,
        public_impact=public_impact,
        typed_blockers=blockers,
    )

    proportionality = _validate_optional_proportionality_evidence(
        record.get("proportionality_evidence")
        or record.get("proportionality_record")
        or record.get("proportionality"),
    )
    if proportionality is not None:
        normalized["proportionality_evidence"] = proportionality

    actual_cost_basis = (
        total_actual_cost_usd
        if total_actual_cost_usd is not None
        else sum(value for value in actual_values if value is not None)
        if is_v2
        else total_actual_cost_usd
    )
    if (
        _is_low_impact(public_impact)
        and _high_cost_low_impact_threshold_exceeded(
            total_actual_cost_usd=actual_cost_basis,
            elapsed_seconds=normalized["elapsed_seconds"] or 0.0,
            human_review_hours=normalized["human_review_hours"] or 0.0,
        )
        and proportionality is None
        and not blockers
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_high_cost_low_impact_without_proportionality",
            (
                "High-cost low-impact runs must preserve proportionality evidence "
                "or emit a typed run-cost blocker."
            ),
            "proportionality_evidence",
        )

    if (
        total_actual_cost_usd is not None
        and total_budget_usd is not None
        and total_budget_usd > 0
        and total_actual_cost_usd > total_budget_usd * 1.1
        and not _has_accepted_budget_change(record)
        and not blockers
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_budget_overrun_change_record_missing",
            "Spending beyond budget must cite an accepted runtime budget-change record.",
            "budget_change_records",
        )

    evidence_ref = _required_text(
        record.get("evidence_ref") or record.get("cas_ref"),
        "evidence_ref",
        "policy_design_run_cost_evidence_ref_missing",
    )
    if not _runtime_artifact_ref(evidence_ref):
        raise RunCostProportionalityError(
            "policy_design_run_cost_evidence_ref_invalid",
            "Run-cost ledger evidence_ref must be a runtime artifact ref.",
            "evidence_ref",
        )
    normalized["evidence_ref"] = evidence_ref

    runtime_event_ref = _required_text(
        record.get("runtime_event_ref"),
        "runtime_event_ref",
        "policy_design_run_cost_runtime_event_ref_missing",
    )
    if not _runtime_event_ref(runtime_event_ref):
        raise RunCostProportionalityError(
            "policy_design_run_cost_runtime_event_ref_invalid",
            "Run-cost ledger must cite a runtime event ref.",
            "runtime_event_ref",
        )
    normalized["runtime_event_ref"] = runtime_event_ref
    if schema_version == RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION:
        normalized["runtime_attempt_binding"] = _validate_runtime_attempt_binding(
            record.get("runtime_attempt_binding")
        )
        attempt_binding = normalized["runtime_attempt_binding"]
        if attempt_binding["run_id"] != normalized["run_id"] or attempt_binding[
            "job_id"
        ] != normalized.get("job_id"):
            raise RunCostProportionalityError(
                "policy_design_run_cost_terminal_attempt_binding_mismatch",
                "V2 ledger identity must match its explicit terminal attempt binding.",
                "runtime_attempt_binding",
            )
        if _normalized_label(attempt_binding["effective_execution_profile"]) != authority_level:
            raise RunCostProportionalityError(
                "policy_design_run_cost_effective_authority_mismatch",
                (
                    "V2 cost authority must match the effective profile from "
                    "the terminal owner source."
                ),
                "authority_level",
            )
    else:
        # Legacy values stay byte-for-byte v1 in CAS. This derived label is not
        # persisted authority and lets every reader keep their limitation visible.
        normalized["verification_status"] = "historical_unverified"
    return normalized


def run_cost_ledger_record_id(record: Mapping[str, Any]) -> str:
    """Return the stable identity for a run-cost proportionality ledger."""

    return _required_text(
        record.get("ledger_id")
        or record.get("run_cost_ledger_id")
        or record.get("record_id")
        or record.get("id"),
        "ledger_id",
        "policy_design_run_cost_ledger_id_missing",
    )


def persist_run_cost_proportionality_ledger(
    store: artifacts.ArtifactStore,
    record: Mapping[str, Any],
    *,
    source_refs: Mapping[str, artifacts.ArtifactRef],
) -> artifacts.ArtifactRef:
    """Persist a ledger bound to each selected artifact used for its cost fields.

    ``source_refs`` is keyed by ledger field, such as ``provider_cost`` or
    ``evidence_depth_budget``. A local mapping alone cannot supply these refs:
    every source must be an exact selected JSON artifact that the store can
    reopen and verify.
    """
    ledger = validate_run_cost_proportionality_ledger(record)
    bindings = _run_cost_source_bindings(ledger)
    if set(source_refs) != {role for role, _reference in bindings}:
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_ref_set_invalid",
            "Persisted run-cost ledgers require one selected source ref per ledger field.",
            "source_refs",
        )

    inputs: list[artifacts.InputRef] = []
    source_payloads: dict[str, Mapping[str, Any]] = {}
    for role, evidence_ref in bindings:
        ref = source_refs[role]
        artifact_id = _content_addressed_artifact_id(evidence_ref)
        if (
            type(ref) is not artifacts.ArtifactRef
            or ref.kind == RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
            or str(ref.artifact_id) != artifact_id
        ):
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_ref_invalid",
                f"Selected CAS source for {role!r} does not match the ledger's evidence ref.",
                f"source_refs.{role}",
            )
        try:
            manifest = store.get_manifest(ref)
            report = store.verify(ref)
            source_payload = artifacts.load_core_json_artifact(store, ref)
        except (OSError, RuntimeError, ValueError, artifacts.ArtifactUnavailableError) as exc:
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_unavailable",
                f"Selected CAS source for {role!r} could not be reopened.",
                f"source_refs.{role}",
            ) from exc
        if (
            manifest.artifact_id != ref.artifact_id
            or manifest.kind != ref.kind
            or manifest.media_type != ref.media_type
            or not report.ok
        ):
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_unavailable",
                f"Selected CAS source for {role!r} failed integrity verification.",
                f"source_refs.{role}",
            )
        if not isinstance(source_payload, Mapping):
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_payload_invalid",
                f"Selected CAS source for {role!r} must contain a JSON object.",
                f"source_refs.{role}",
            )
        if ledger["schema_version"] == RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION:
            _verify_run_cost_source_manifest_contract(role, ref, manifest, source_payload)
        source_payloads[role] = source_payload
        inputs.append(artifacts.input_ref_from_artifact_ref(ref, role=f"run_cost:{role}"))

    if ledger["schema_version"] == RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION:
        _assert_ledger_matches_selected_sources(ledger, source_payloads, source_refs)

    schema = _run_cost_artifact_schema(ledger["schema_version"])
    producer = (
        _RUN_COST_ARTIFACT_PRODUCER
        if ledger["schema_version"] == RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION
        else _RUN_COST_LEGACY_ARTIFACT_PRODUCER
    )

    return store.put_json(
        ledger,
        artifacts.PutOptions(
            kind=RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND,
            media_type="application/json",
            schema=schema,
            producer=producer,
            inputs=inputs,
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def load_run_cost_proportionality_ledger(
    store: artifacts.ArtifactStore,
    ref: artifacts.ArtifactRef,
    *,
    expected_run_id: str | None = None,
    expected_job_id: str | None = None,
    verified_owner_source: object | None = None,
    require_verified: bool = False,
) -> dict[str, Any]:
    """Reopen, semantically recompute, and optionally source-bind one cost ledger.

    V1 records are returned with ``historical_unverified`` status. V2 records
    become verified only when the caller supplies the live terminal owner join
    recomputed from ControlJob, its terminal event/outbox, and the indexed run.
    """
    if (
        type(ref) is not artifacts.ArtifactRef
        or ref.kind != RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_artifact_ref_invalid",
            "Run-cost ledger reads require an exact selected JSON artifact ref.",
            "artifact_ref",
        )
    try:
        manifest = store.get_manifest(ref)
        report = store.verify(ref)
        payload = artifacts.load_core_json_artifact(store, ref)
    except (OSError, RuntimeError, ValueError, artifacts.ArtifactUnavailableError) as exc:
        raise RunCostProportionalityError(
            "policy_design_run_cost_artifact_unavailable",
            "The selected run-cost ledger artifact could not be reopened.",
            "artifact_ref",
        ) from exc
    if (
        manifest.kind != RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND
        or manifest.media_type != "application/json"
        or not report.ok
        or not isinstance(payload, Mapping)
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_artifact_schema_invalid",
            "The selected artifact does not match the persisted run-cost ledger schema.",
            "artifact_ref",
        )
    ledger = validate_run_cost_proportionality_ledger(payload)
    if manifest.artifact_schema != _run_cost_artifact_schema(ledger["schema_version"]):
        raise RunCostProportionalityError(
            "policy_design_run_cost_artifact_schema_invalid",
            "The selected artifact schema does not match its ledger version.",
            "artifact_ref",
        )
    if expected_run_id is not None and ledger["run_id"] != expected_run_id:
        raise RunCostProportionalityError(
            "policy_design_run_cost_artifact_run_id_mismatch",
            "Persisted cost ledger belongs to a different runtime run.",
            "run_id",
        )
    if expected_job_id is not None and ledger.get("job_id") != expected_job_id:
        raise RunCostProportionalityError(
            "policy_design_run_cost_artifact_job_id_mismatch",
            "Persisted cost ledger belongs to a different runtime job.",
            "job_id",
        )

    expected_inputs = [
        artifacts.InputRef(
            artifact_id=artifacts.ArtifactID(_content_addressed_artifact_id(evidence_ref)),
            role=f"run_cost:{role}",
            manifest_profile_sha256=source_ref_profile,
        )
        for role, evidence_ref, source_ref_profile in _run_cost_manifest_bindings(ledger, manifest)
    ]
    if manifest.inputs != expected_inputs:
        raise RunCostProportionalityError(
            "policy_design_run_cost_artifact_lineage_mismatch",
            "Persisted cost ledger inputs do not match the ledger's confirmed source refs.",
            "inputs",
        )
    source_payloads: dict[str, Mapping[str, Any]] = {}
    source_refs: dict[str, artifacts.ArtifactRef] = {}
    for input_ref in manifest.inputs:
        try:
            if input_ref.manifest_profile_sha256 is None:
                raise ValueError("unselected_source_manifest")
            source_manifest = artifacts.resolve_manifest_by_profile(
                store,
                input_ref.artifact_id,
                input_ref.manifest_profile_sha256,
            )
            source_ref = artifacts.artifact_ref_for_manifest(source_manifest)
            source_report = store.verify(source_ref)
            source_payload = artifacts.load_core_json_artifact(store, source_ref)
        except (OSError, RuntimeError, ValueError, artifacts.ArtifactUnavailableError) as exc:
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_unavailable",
                "A confirmed run-cost input is no longer available in the artifact store.",
                "inputs",
            ) from exc
        if not source_report.ok:
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_unavailable",
                "A confirmed run-cost input failed integrity verification.",
                "inputs",
            )
        if not isinstance(source_payload, Mapping):
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_payload_invalid",
                "A confirmed run-cost input is not a JSON object.",
                f"inputs.{input_ref.role}",
            )
        source_role = input_ref.role.removeprefix("run_cost:")
        if ledger["schema_version"] == RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION:
            _verify_run_cost_source_manifest_contract(
                source_role,
                source_ref,
                source_manifest,
                source_payload,
            )
        source_payloads[source_role] = source_payload
        source_refs[source_role] = source_ref
    if ledger["schema_version"] == RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION:
        ledger["verification_status"] = "historical_unverified"
        if require_verified:
            raise RunCostProportionalityError(
                "policy_design_run_cost_historical_unverified",
                "Historical v1 run-cost evidence is preserved but cannot satisfy a live claim.",
                "schema_version",
            )
        return ledger

    _assert_ledger_matches_selected_sources(ledger, source_payloads, source_refs)
    expected_binding = (
        _runtime_attempt_binding_from_owner_source(verified_owner_source)
        if verified_owner_source is not None
        else None
    )
    if expected_binding is None:
        ledger["verification_status"] = "source_recomputed_owner_unverified"
        if require_verified:
            raise RunCostProportionalityError(
                "policy_design_run_cost_terminal_attempt_source_missing",
                "A live terminal ControlJob owner source is required to verify this ledger.",
                "runtime_attempt_binding",
            )
        return ledger
    if expected_binding != ledger["runtime_attempt_binding"]:
        raise RunCostProportionalityError(
            "policy_design_run_cost_terminal_attempt_binding_mismatch",
            "The ledger attempt does not match the freshly reconciled terminal owner source.",
            "runtime_attempt_binding",
        )
    ledger["verification_status"] = "verified"
    return ledger


def _run_cost_artifact_schema(schema_version: str) -> artifacts.SchemaInfo:
    if schema_version == RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION:
        return _RUN_COST_ARTIFACT_SCHEMA
    if schema_version == RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION:
        return _RUN_COST_LEGACY_ARTIFACT_SCHEMA
    raise RunCostProportionalityError(
        "policy_design_run_cost_schema_version_invalid",
        "Run-cost proportionality ledger schema version is unsupported.",
        "schema_version",
    )


def _validate_runtime_attempt_binding(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise RunCostProportionalityError(
            "policy_design_run_cost_terminal_attempt_binding_missing",
            "V2 run-cost ledgers require an explicit terminal attempt binding.",
            "runtime_attempt_binding",
        )
    row = dict(value)
    if row.get("schema_version") != _RUN_COST_ATTEMPT_BINDING_SCHEMA_VERSION:
        raise RunCostProportionalityError(
            "policy_design_run_cost_terminal_attempt_binding_invalid",
            "Terminal attempt binding must use its versioned owner-source contract.",
            "runtime_attempt_binding.schema_version",
        )
    expected_fields = {
        "schema_version",
        "job_id",
        "run_id",
        "tenant_id",
        "cell_id",
        "requested_execution_profile",
        "effective_execution_profile",
        "attempt",
        "terminal_state",
        "lease_owner",
        "completion_event_id",
        "completion_event_payload_sha256",
        "completion_outbox_event_id",
        "core_run_id",
    }
    if set(row) != expected_fields:
        raise RunCostProportionalityError(
            "policy_design_run_cost_terminal_attempt_binding_invalid",
            "Terminal attempt binding fields must match the versioned owner-source contract.",
            "runtime_attempt_binding",
        )
    for field in (
        "job_id",
        "run_id",
        "tenant_id",
        "cell_id",
        "effective_execution_profile",
        "lease_owner",
        "completion_event_payload_sha256",
        "completion_outbox_event_id",
        "core_run_id",
    ):
        row[field] = _required_text(
            row.get(field),
            f"runtime_attempt_binding.{field}",
            "policy_design_run_cost_terminal_attempt_binding_invalid",
        )
    requested_profile = row.get("requested_execution_profile")
    if requested_profile is not None:
        row["requested_execution_profile"] = _required_text(
            requested_profile,
            "runtime_attempt_binding.requested_execution_profile",
            "policy_design_run_cost_terminal_attempt_binding_invalid",
        )
    attempt = row.get("attempt")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
        raise RunCostProportionalityError(
            "policy_design_run_cost_terminal_attempt_binding_invalid",
            "Terminal attempt binding requires an explicit non-negative integer attempt.",
            "runtime_attempt_binding.attempt",
        )
    completion_event_id = row.get("completion_event_id")
    if (
        isinstance(completion_event_id, bool)
        or not isinstance(completion_event_id, int)
        or completion_event_id < 0
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_terminal_attempt_binding_invalid",
            "Terminal attempt binding requires an explicit completion event id.",
            "runtime_attempt_binding.completion_event_id",
        )
    digest = row["completion_event_payload_sha256"]
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise RunCostProportionalityError(
            "policy_design_run_cost_terminal_attempt_binding_invalid",
            "Completion event payload digest must be a lowercase SHA-256 value.",
            "runtime_attempt_binding.completion_event_payload_sha256",
        )
    if row.get("terminal_state") != "completed":
        raise RunCostProportionalityError(
            "policy_design_run_cost_terminal_attempt_not_completed",
            "Run-cost closeout requires an explicitly completed runtime attempt.",
            "runtime_attempt_binding.terminal_state",
        )
    row["terminal_state"] = "completed"
    return row


def _runtime_attempt_binding_from_owner_source(owner_source: object) -> dict[str, Any]:
    try:
        from polisyos.runtime.http.services.debug import _ScorecardControlJobOwnerSource

        if type(owner_source) is not _ScorecardControlJobOwnerSource:
            raise TypeError("not a source-recomputed ControlJob owner join")
        binding = owner_source.as_owner_binding()
        row = {
            "schema_version": _RUN_COST_ATTEMPT_BINDING_SCHEMA_VERSION,
            **binding,
            "terminal_state": "completed",
            "completion_event_id": owner_source.completion_event_id,
            "completion_event_payload_sha256": owner_source.completion_event_payload_sha256,
            "completion_outbox_event_id": owner_source.completion_outbox_event_id,
            "core_run_id": owner_source.core_run_id,
        }
        return _validate_runtime_attempt_binding(row)
    except (AttributeError, ImportError, TypeError, ValueError) as exc:
        raise RunCostProportionalityError(
            "policy_design_run_cost_terminal_attempt_source_missing",
            "A source-recomputed completed ControlJob owner join is required.",
            "runtime_attempt_binding",
        ) from exc


def _assert_ledger_matches_selected_sources(
    ledger: Mapping[str, Any],
    source_payloads: Mapping[str, Mapping[str, Any]],
    selected_source_refs: Mapping[str, artifacts.ArtifactRef],
) -> None:
    """Reproject v2 semantics from exact selected CAS source payloads."""
    if ledger.get("schema_version") != RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION:
        return
    source_refs = dict(_run_cost_source_bindings(ledger))
    case_ref = source_refs.get("ledger")
    selected_case_ref = selected_source_refs.get("ledger")
    if case_ref is None:
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_ref_missing",
            "V2 semantic recomputation requires the selected Policy Design Case.",
            "source_refs.ledger",
        )
    if (
        type(selected_case_ref) is not artifacts.ArtifactRef
        or selected_case_ref.manifest_profile_sha256 is None
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_ref_missing",
            "V2 semantic recomputation requires the exact selected Policy Design Case ref.",
            "source_refs.ledger",
        )
    for role in (
        "scientist_budget",
        "doe_search_budget",
        "evidence_depth_budget",
        "proportionality_evidence",
        *(key for key in source_refs if key.startswith("budget_change:")),
    ):
        if role in source_refs and source_refs[role] != case_ref:
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_role_mismatch",
                f"V2 {role!r} must be recomputed from the selected Policy Design Case source.",
                f"source_refs.{role}",
            )
    performance_ref = source_refs.get("runtime_performance_budget")
    if performance_ref is None or source_refs.get("elapsed_time_budget") != performance_ref:
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_role_mismatch",
            "Runtime cost and elapsed time must bind to the same selected performance source.",
            "source_refs.elapsed_time_budget",
        )
    required_roles = {
        "ledger",
        "runtime_performance_budget",
        "foundry_cost_model",
        "scientist_budget",
        "doe_search_budget",
        "provider_cost",
        "elapsed_time_budget",
        "human_review_burden",
    }
    if not required_roles.issubset(source_payloads):
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_payload_missing",
            "V2 semantic recomputation is missing a required selected source payload.",
            "source_refs",
        )

    case = source_payloads["ledger"]
    performance = source_payloads["runtime_performance_budget"]
    attempt_binding = ledger["runtime_attempt_binding"]
    case_job_id = _text(case.get("job_id"))
    case_run_id = _text(case.get("run_id") or case.get("case_run_id"))
    case_tenant_id = _text(case.get("tenant_id"))
    case_cell_id = _text(case.get("cell_id"))
    if (
        case_job_id != attempt_binding["job_id"]
        or case_run_id != attempt_binding["run_id"]
        or (case_tenant_id is not None and case_tenant_id != attempt_binding["tenant_id"])
        or (case_cell_id is not None and case_cell_id != attempt_binding["cell_id"])
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_case_owner_scope_mismatch",
            (
                "Selected Policy Design Case job/run scope does not match the terminal owner; "
                "tenant and cell are also compared when present."
            ),
            "source_refs.ledger",
        )
    performance_binding = _mapping(performance.get("runtime_binding"))
    if (
        performance_binding.get("job_id") not in {None, attempt_binding["job_id"]}
        or performance_binding.get("run_id") not in {None, attempt_binding["run_id"]}
        or performance_binding.get("core_run_id") not in {None, attempt_binding["core_run_id"]}
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_performance_source_binding_mismatch",
            "Performance source job/run scope differs from the terminal owner binding.",
            "source_refs.runtime_performance_budget",
        )
    if performance_binding.get("binding_status") == "independently_reconciled":
        try:
            performance_owner_case_ref = artifacts.ArtifactRef.model_validate(
                performance_binding.get("owner_case_ref")
            )
        except (TypeError, ValueError) as exc:
            raise RunCostProportionalityError(
                "policy_design_run_cost_performance_source_binding_mismatch",
                "Performance source owner ref is not an exact selected artifact ref.",
                "source_refs.runtime_performance_budget",
            ) from exc
        if (
            performance_binding.get("job_id") != attempt_binding["job_id"]
            or performance_binding.get("run_id") != attempt_binding["run_id"]
            or performance_binding.get("core_run_id") != attempt_binding["core_run_id"]
            or performance_binding.get("attempt") != attempt_binding["attempt"]
            or performance_owner_case_ref != selected_case_ref
        ):
            raise RunCostProportionalityError(
                "policy_design_run_cost_performance_source_binding_mismatch",
                (
                    "Performance source does not bind to the exact selected case and "
                    "completed attempt."
                ),
                "source_refs.runtime_performance_budget",
            )
    foundry = source_payloads["foundry_cost_model"]
    provider = source_payloads["provider_cost"]
    review = source_payloads["human_review_burden"]
    runtime_refs = {
        "policy_design_case_ref": case_ref,
        "performance_budget_ref": performance_ref,
        "foundry_method_report_ref": source_refs["foundry_cost_model"],
        "provider_model_quality_ledger_ref": source_refs["provider_cost"],
        "human_review_calibration_report_ref": source_refs["human_review_burden"],
    }
    quality_evidence: dict[str, Any] = {
        "policy_design_case": case,
        "foundry_method_report": foundry,
        "provider_model_quality_ledger": provider,
        "human_review_calibration": review,
    }
    job_payload = {
        "job_id": ledger.get("job_id"),
        "run_id": ledger.get("run_id"),
        "state": ledger["runtime_attempt_binding"]["terminal_state"],
        "runtime_event_ref": ledger["runtime_event_ref"],
        "progress": {
            "details": {
                "runtime_quality_refs": runtime_refs,
                "canary_performance_budget": performance,
            }
        },
    }
    _require_explicit_runtime_cost_measurements(
        case=case,
        performance_budget=performance,
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=None,
    )
    expected = build_run_cost_proportionality_ledger_from_quality_context(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        canary_kind=str(ledger["authority_level"]),
        evidence_ref=case_ref,
        runtime_event_ref=str(ledger["runtime_event_ref"]),
        runtime_attempt_binding=ledger["runtime_attempt_binding"],
        runtime_owner_case_ref=selected_case_ref,
    )
    semantic_fields = (
        "run_id",
        "job_id",
        "authority_level",
        "public_impact",
        *_COMPONENT_FIELDS,
        "total_actual_cost_usd",
        "total_budget_usd",
        "total_actual_cost_status",
        "total_budget_status",
        "cost_measurement_status",
        "elapsed_seconds",
        "human_review_hours",
        "evidence_depth_budget",
        "proportionality_evidence",
        "budget_change_records",
        "evidence_ref",
        "runtime_event_ref",
        "runtime_attempt_binding",
    )
    for field in semantic_fields:
        if expected.get(field) != ledger.get(field):
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_recomputation_mismatch",
                (
                    f"V2 ledger field {field!r} differs from fresh recomputation "
                    "of its selected sources."
                ),
                field,
            )


def persist_run_cost_proportionality_ledger_from_quality_context(
    store: artifacts.ArtifactStore,
    *,
    quality_evidence: Mapping[str, Any],
    selected_refs: Mapping[str, artifacts.ArtifactRef],
    runtime_event_ref: str,
    job_payload: Mapping[str, Any] | None = None,
    run_payload: Mapping[str, Any] | None = None,
    canary_kind: str | None = None,
    verified_owner_source: object | None = None,
) -> artifacts.ArtifactRef:
    """Build and persist a run-cost ledger from runtime-selected source artifacts.

    This production path never promotes inline refs by themselves. The case and
    every source binding must resolve to an exact selected ``ArtifactRef`` that
    the store can reopen. The runtime event reference must be supplied by the
    caller from the runtime record; this function does not invent one.
    """
    case = quality_evidence.get("policy_design_case")
    if not isinstance(case, Mapping):
        raise RunCostProportionalityError(
            "policy_design_run_cost_case_missing",
            "Run-cost projection requires a Policy Design Case payload.",
            "policy_design_case",
        )
    case_ref = selected_refs.get("policy_design_case_ref")
    if (
        type(case_ref) is not artifacts.ArtifactRef
        or case_ref.media_type != "application/json"
        or case_ref.manifest_profile_sha256 is None
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_case_selected_ref_missing",
            "Runtime projection requires the exact selected Policy Design Case artifact.",
            "selected_refs.policy_design_case_ref",
        )
    event_ref = _text(runtime_event_ref)
    if event_ref is None or not _runtime_event_ref(event_ref):
        raise RunCostProportionalityError(
            "policy_design_run_cost_runtime_event_ref_missing",
            "Runtime projection requires an explicit runtime event reference.",
            "runtime_event_ref",
        )

    attempt_binding = _runtime_attempt_binding_from_owner_source(verified_owner_source)
    ledger = build_run_cost_proportionality_ledger_from_quality_context(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=run_payload,
        canary_kind=canary_kind,
        evidence_ref=str(case_ref.artifact_id),
        runtime_event_ref=event_ref,
        runtime_attempt_binding=attempt_binding,
        runtime_owner_case_ref=case_ref,
    )
    source_refs = _selected_run_cost_source_refs(ledger, selected_refs)
    performance_budget, _performance_source = _performance_budget_from_context(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=run_payload,
    )
    _require_explicit_runtime_cost_measurements(
        case=case,
        performance_budget=performance_budget,
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=run_payload,
    )
    _verify_runtime_cost_source_payloads(
        store,
        source_refs,
        case=case,
        performance_budget=performance_budget,
        quality_evidence=quality_evidence,
    )
    return persist_run_cost_proportionality_ledger(
        store,
        ledger,
        source_refs=source_refs,
    )


def _selected_run_cost_source_refs(
    ledger: Mapping[str, Any],
    selected_refs: Mapping[str, artifacts.ArtifactRef],
) -> dict[str, artifacts.ArtifactRef]:
    role_ref_keys: dict[str, tuple[str, ...]] = {
        "ledger": ("policy_design_case_ref",),
        "runtime_performance_budget": (
            "performance_budget_ref",
            "canary_performance_budget_ref",
        ),
        "foundry_cost_model": ("foundry_method_report_ref",),
        "scientist_budget": ("policy_design_case_ref",),
        "doe_search_budget": ("policy_design_case_ref",),
        "provider_cost": ("provider_model_quality_ledger_ref",),
        "elapsed_time_budget": (
            "performance_budget_ref",
            "canary_performance_budget_ref",
        ),
        "human_review_burden": ("human_review_calibration_report_ref",),
        "evidence_depth_budget": ("policy_design_case_ref",),
        "proportionality_evidence": ("policy_design_case_ref",),
    }
    result: dict[str, artifacts.ArtifactRef] = {}
    for role, evidence_ref in _run_cost_source_bindings(ledger):
        try:
            expected_id = _content_addressed_artifact_id(evidence_ref)
        except RunCostProportionalityError as exc:
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_ref_not_selected",
                f"Run-cost source for {role!r} is not an exact selected CAS artifact.",
                f"source_refs.{role}",
            ) from exc
        allowed_keys = role_ref_keys.get(role)
        candidates = [
            selected_refs[key]
            for key in (allowed_keys or tuple(selected_refs))
            if key in selected_refs
            and type(selected_refs[key]) is artifacts.ArtifactRef
            and str(selected_refs[key].artifact_id) == expected_id
            and selected_refs[key].media_type == "application/json"
            and selected_refs[key].manifest_profile_sha256 is not None
        ]
        unique_candidates = {
            (
                str(candidate.artifact_id),
                candidate.kind,
                candidate.media_type,
                candidate.manifest_profile_sha256,
            ): candidate
            for candidate in candidates
        }
        if len(unique_candidates) != 1:
            code = (
                "policy_design_run_cost_source_ref_ambiguous"
                if unique_candidates
                else "policy_design_run_cost_source_ref_not_selected"
            )
            raise RunCostProportionalityError(
                code,
                f"Run-cost source for {role!r} does not have one exact runtime-selected ref.",
                f"source_refs.{role}",
            )
        result[role] = next(iter(unique_candidates.values()))
    return result


def _require_explicit_runtime_cost_measurements(
    *,
    case: Mapping[str, Any],
    performance_budget: Mapping[str, Any],
    quality_evidence: Mapping[str, Any],
    job_payload: Mapping[str, Any] | None,
    run_payload: Mapping[str, Any] | None,
) -> None:
    """Require policy semantics while leaving absent measurements explicitly unknown.

    Monetary amounts and timing are projected as nullable fields with a status in v2.
    Missing values are not a reason to fabricate a zero or reject independently
    established components.
    """
    del performance_budget, job_payload, run_payload

    for field, keys in (
        ("authority_level", _AUTHORITY_LABEL_KEYS),
        ("public_impact", _PUBLIC_IMPACT_LABEL_KEYS),
    ):
        if not _has_explicit_value(case, keys):
            raise RunCostProportionalityError(
                "policy_design_run_cost_measurement_missing",
                f"Run-cost field {field!r} is not established by an explicit runtime input.",
                field,
            )

    synthesis = _best_synthesis_report(case)
    saturation = _mapping(synthesis.get("information_saturation"))
    for field, value in (
        (
            "evidence_depth_budget.stopping_rule",
            synthesis.get("stopping_rule") or saturation.get("stopping_rule"),
        ),
        (
            "evidence_depth_budget.stopping_decision",
            synthesis.get("stopping_decision") or saturation.get("stopping_decision"),
        ),
        (
            "evidence_depth_budget.observed_heterogeneity",
            saturation.get("observed_heterogeneity")
            or synthesis.get("observed_heterogeneity")
            or case.get("observed_heterogeneity"),
        ),
    ):
        if _text(value) is None:
            raise RunCostProportionalityError(
                "policy_design_run_cost_measurement_missing",
                f"Run-cost field {field!r} is not established by an explicit runtime input.",
                field,
            )


def _verify_runtime_cost_source_payloads(
    store: artifacts.ArtifactStore,
    source_refs: Mapping[str, artifacts.ArtifactRef],
    *,
    case: Mapping[str, Any],
    performance_budget: Mapping[str, Any],
    quality_evidence: Mapping[str, Any],
) -> None:
    payloads: dict[str, Mapping[str, Any]] = {
        "ledger": case,
        "runtime_performance_budget": performance_budget,
        "foundry_cost_model": _mapping(quality_evidence.get("foundry_method_report")),
        "scientist_budget": case,
        "doe_search_budget": case,
        "provider_cost": _mapping(quality_evidence.get("provider_model_quality_ledger")),
        "elapsed_time_budget": performance_budget,
        "human_review_burden": _mapping(quality_evidence.get("human_review_calibration")),
        "evidence_depth_budget": case,
        "proportionality_evidence": case,
    }
    for role, selected_ref in source_refs.items():
        payload = payloads.get(role)
        if payload is None:
            if role.startswith("budget_change:"):
                payload = case
            else:
                raise RunCostProportionalityError(
                    "policy_design_run_cost_source_role_unsupported",
                    f"Run-cost source role {role!r} has no runtime context payload binding.",
                    f"source_refs.{role}",
                )
        try:
            selected_payload = artifacts.load_core_json_artifact(store, selected_ref)
        except (OSError, RuntimeError, ValueError, artifacts.ArtifactUnavailableError) as exc:
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_unavailable",
                f"Selected runtime source for {role!r} could not be reopened.",
                f"source_refs.{role}",
            ) from exc
        if selected_payload != payload:
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_context_mismatch",
                f"In-memory runtime context for {role!r} differs from its selected CAS bytes.",
                f"source_refs.{role}",
            )


def _has_explicit_number(value: object, keys: Sequence[str]) -> bool:
    if isinstance(value, Mapping):
        for key in keys:
            candidate = value.get(key)
            if candidate is None or isinstance(candidate, bool):
                continue
            if _optional_float(candidate) is not None:
                return True
        return any(_has_explicit_number(child, keys) for child in value.values())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(_has_explicit_number(item, keys) for item in value)
    return False


def _has_explicit_value(value: object, keys: Sequence[str]) -> bool:
    if not isinstance(value, Mapping):
        return False
    for key in keys:
        candidate = value.get(key)
        if isinstance(candidate, Mapping):
            if _first_normalized_label_from_values((candidate,), keys=keys) is not None:
                return True
        elif _text(candidate) is not None:
            return True
    return False


def validate_run_cost_proportionality_blocker(
    blocker: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate a typed blocker that stands in for a missing run-cost ledger."""

    if not isinstance(blocker, Mapping):
        raise RunCostProportionalityError(
            "policy_design_run_cost_blocker_invalid",
            "Run-cost proportionality blocker must be a mapping.",
            "blockers",
        )
    row = dict(blocker)
    if _normalized_label(row.get("status") or row.get("decision")) != "blocked":
        raise RunCostProportionalityError(
            "policy_design_run_cost_blocker_status_invalid",
            "Run-cost proportionality blockers must have blocked status.",
            "blockers.status",
        )
    row["code"] = _required_text(
        row.get("code"),
        "code",
        "policy_design_run_cost_blocker_code_missing",
    )
    row["message"] = _required_text(
        row.get("message") or row.get("downstream_impact"),
        "message",
        "policy_design_run_cost_blocker_message_missing",
    )
    evidence_ref = _required_text(
        row.get("evidence_ref") or row.get("cas_ref"),
        "evidence_ref",
        "policy_design_run_cost_blocker_evidence_ref_missing",
    )
    if not _runtime_artifact_ref(evidence_ref):
        raise RunCostProportionalityError(
            "policy_design_run_cost_blocker_evidence_ref_invalid",
            "Run-cost proportionality blockers must cite runtime artifact refs.",
            "blockers.evidence_ref",
        )
    row["evidence_ref"] = evidence_ref
    runtime_event_ref = _required_text(
        row.get("runtime_event_ref"),
        "runtime_event_ref",
        "policy_design_run_cost_blocker_runtime_event_ref_missing",
    )
    if not _runtime_event_ref(runtime_event_ref):
        raise RunCostProportionalityError(
            "policy_design_run_cost_blocker_runtime_event_ref_invalid",
            "Run-cost proportionality blockers must cite runtime event refs.",
            "blockers.runtime_event_ref",
        )
    row["runtime_event_ref"] = runtime_event_ref
    return row


def build_run_cost_proportionality_ledger_from_quality_context(
    *,
    quality_evidence: Mapping[str, Any],
    case: Mapping[str, Any] | None = None,
    job_payload: Mapping[str, Any] | None = None,
    run_payload: Mapping[str, Any] | None = None,
    canary_kind: str | None = None,
    evidence_ref: str | None = None,
    runtime_event_ref: str | None = None,
    runtime_attempt_binding: Mapping[str, Any] | None = None,
    runtime_owner_case_ref: artifacts.ArtifactRef | None = None,
) -> dict[str, Any]:
    """Project Wave 30 run-cost ledger evidence from runtime quality context.

    Args:
        quality_evidence: Selected runtime-quality source payloads.
        case: Optional explicit Policy Design Case payload.
        job_payload: Current control-job payload.
        run_payload: Current indexed run payload.
        canary_kind: Current runtime authority profile.
        evidence_ref: Content address of the case source.
        runtime_event_ref: Explicit terminal runtime event reference.
        runtime_attempt_binding: Source-recomputed terminal attempt binding.
        runtime_owner_case_ref: Exact selected case CAS ref required to bind
            performance timing to the same selected manifest profile.

    Returns:
        A run-cost ledger projected from the supplied runtime evidence.
    """

    case_payload = case if isinstance(case, Mapping) else quality_evidence.get("policy_design_case")
    if not isinstance(case_payload, Mapping):
        raise RunCostProportionalityError(
            "policy_design_run_cost_case_missing",
            "Run-cost projection requires a Policy Design Case payload.",
            "policy_design_case",
        )

    refs = _runtime_refs_from_quality_context(
        quality_evidence=quality_evidence,
        case=case_payload,
        job_payload=job_payload,
        run_payload=run_payload,
    )
    run_id = _text(
        _nested_get(job_payload, "run_id")
        or _nested_get(run_payload, "run_id")
        or case_payload.get("run_id")
        or case_payload.get("case_run_id")
    )
    if run_id is None:
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_run_id_missing",
            "Run-cost projection requires a runtime run_id.",
            "run_id",
        )
    job_id = _text(
        _nested_get(job_payload, "job_id")
        or _nested_get(run_payload, "job_id")
        or case_payload.get("job_id")
    )

    authority_level = _effective_authority_level(case_payload, canary_kind=canary_kind)
    public_impact = _first_normalized_label_from_values(
        (
            case_payload.get("public_impact"),
            case_payload.get("public_impact_class"),
            _nested_get(case_payload, "public_impact"),
            _default_public_impact(authority_level, canary_kind),
        ),
        keys=_PUBLIC_IMPACT_LABEL_KEYS,
    )

    performance_budget, performance_budget_source = _performance_budget_from_context(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=run_payload,
    )
    wall_duration_ms = (
        _selected_canary_job_total_duration_ms(job_payload=job_payload, run_payload=run_payload)
        if runtime_attempt_binding is not None
        else _selected_wall_duration_ms(job_payload=job_payload, run_payload=run_payload)
    )
    if runtime_attempt_binding is not None:
        if performance_budget_source != "canary_performance_budget":
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_contract_mismatch",
                "V2 run-cost projection requires the canonical selected performance source.",
                "source_refs.runtime_performance_budget",
            )
        attempt_bound = _performance_source_attempt_bound(
            performance_budget,
            runtime_attempt_binding=runtime_attempt_binding,
            owner_case_ref=runtime_owner_case_ref,
        )
        source_duration_ms = _performance_actual_ms(performance_budget) if attempt_bound else None
        if (
            source_duration_ms is not None
            and wall_duration_ms is not None
            and not math.isclose(source_duration_ms, wall_duration_ms, abs_tol=1.0)
        ):
            raise RunCostProportionalityError(
                "policy_design_run_cost_performance_duration_mismatch",
                "Selected performance duration differs from current owner job timestamps.",
                "elapsed_time_budget.actual_seconds",
            )
        actual_duration_ms = source_duration_ms
        elapsed_seconds = source_duration_ms / 1000.0 if source_duration_ms is not None else None
    elif wall_duration_ms is not None:
        actual_duration_ms = wall_duration_ms
        elapsed_seconds = wall_duration_ms / 1000.0
    elif performance_budget_source == "canary_performance_budget":
        actual_duration_ms = _legacy_performance_actual_ms(performance_budget)
        elapsed_seconds = actual_duration_ms / 1000.0
    elif _rows(performance_budget.get("phase_budgets")):
        raise RunCostProportionalityError(
            "policy_design_run_cost_elapsed_time_not_established",
            (
                "Run performance phase durations do not establish the complete wall-clock "
                "duration; a same-record runtime timestamp pair is required."
            ),
            "elapsed_time_budget.actual_seconds",
        )
    else:
        # Preserve the empty-evidence default for historical records with no timing rows.
        actual_duration_ms = 0.0
        elapsed_seconds = 0.0
    performance_ref = _source_ref(
        refs,
        ("performance_budget_ref", "canary_performance_budget_ref", "quality_report_ref"),
        run_id=run_id,
        slug="performance-budget",
    )
    foundry_ref = _source_ref(
        refs,
        ("foundry_method_report_ref",),
        run_id=run_id,
        slug="foundry-method-report",
    )
    scientist_ref = _source_ref(
        refs,
        ("policy_design_case_ref", "quality_report_ref"),
        run_id=run_id,
        slug="scientist-budget",
    )
    doe_ref = _source_ref(
        refs,
        ("policy_design_case_ref", "fabric_retrieval_trace_ref"),
        run_id=run_id,
        slug="doe-search-budget",
    )
    provider_ref = _source_ref(
        refs,
        ("provider_model_quality_ledger_ref",),
        run_id=run_id,
        slug="provider-model-quality-ledger",
    )
    human_review_ref = _source_ref(
        refs,
        ("human_review_calibration_report_ref",),
        run_id=run_id,
        slug="human-review-calibration",
    )
    case_ref = _source_ref(
        refs,
        ("policy_design_case_ref", "quality_scorecard_ref", "quality_report_ref"),
        run_id=run_id,
        slug="policy-design-case",
    )

    synthesis = _best_synthesis_report(case_payload)
    synthesis_run_cost = _mapping(synthesis.get("run_cost_proportionality"))
    is_v2 = runtime_attempt_binding is not None
    foundry_cost = _foundry_cost_usd(quality_evidence)
    provider_cost = _provider_cost_usd(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=run_payload,
    )
    scientist_budget = _scientist_budget_component(
        case_payload,
        synthesis_run_cost=synthesis_run_cost,
        evidence_ref=scientist_ref,
    )
    doe_budget = _doe_search_budget_component(case_payload, evidence_ref=doe_ref)
    foundry_budget = _report_budget_usd(quality_evidence.get("foundry_method_report"))
    provider_budget = _provider_budget_usd(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=run_payload,
    )
    human_review = _human_review_burden_component(
        quality_evidence,
        evidence_ref=human_review_ref,
    )
    if is_v2:
        runtime_component = _versioned_cost_component(None, None, performance_ref)
        foundry_component = _versioned_cost_component(foundry_cost, foundry_budget, foundry_ref)
        scientist_component = _versioned_cost_component(
            scientist_budget["actual_cost_usd"],
            scientist_budget["budget_usd"],
            scientist_ref,
            observed_marginal_cost_usd=scientist_budget["observed_marginal_cost_usd"],
        )
        doe_component = _versioned_cost_component(
            doe_budget["actual_cost_usd"],
            doe_budget["budget_usd"],
            doe_ref,
            observed_search_record_count=doe_budget["observed_search_record_count"],
        )
        provider_component = _versioned_cost_component(provider_cost, provider_budget, provider_ref)
        elapsed_component = _versioned_time_component(
            actual_seconds=elapsed_seconds,
            budget_seconds=(
                _performance_budget_ms(performance_budget) / 1000.0
                if _performance_budget_ms(performance_budget) is not None
                else None
            ),
            evidence_ref=performance_ref,
        )
        human_component = _versioned_review_component(human_review)
        cost_values = [
            component["actual_cost_usd"]
            for component in (
                runtime_component,
                foundry_component,
                scientist_component,
                doe_component,
                provider_component,
            )
        ]
        budget_values = [
            component["budget_usd"]
            for component in (
                runtime_component,
                foundry_component,
                scientist_component,
                doe_component,
                provider_component,
            )
        ]
        total_actual_cost = (
            sum(value for value in cost_values if value is not None)
            if all(value is not None for value in cost_values)
            else None
        )
        total_budget = (
            sum(value for value in budget_values if value is not None)
            if all(value is not None for value in budget_values)
            else None
        )
    else:
        runtime_component = {
            "actual_cost_usd": _first_number(
                performance_budget, ("actual_cost_usd", "cost_usd", "compute_cost_usd")
            )
            or 0.0,
            "budget_usd": _first_number(
                performance_budget,
                ("budget_usd", "max_cost_usd", "reserved_budget_usd", "cost_budget_usd"),
            )
            or 0.0,
            "actual_duration_ms": actual_duration_ms,
            "budget_duration_ms": _legacy_performance_budget_ms(performance_budget),
            "evidence_ref": performance_ref,
        }
        foundry_component = {
            "actual_cost_usd": foundry_cost or 0.0,
            "budget_usd": foundry_budget or 0.0,
            "evidence_ref": foundry_ref,
        }
        scientist_component = dict(scientist_budget)
        scientist_component["actual_cost_usd"] = scientist_component["actual_cost_usd"] or 0.0
        scientist_component["budget_usd"] = scientist_component["budget_usd"] or 0.0
        doe_component = dict(doe_budget)
        doe_component["actual_cost_usd"] = doe_component["actual_cost_usd"] or 0.0
        doe_component["budget_usd"] = doe_component["budget_usd"] or 0.0
        provider_component = {
            "actual_cost_usd": provider_cost or 0.0,
            "budget_usd": provider_budget or 0.0,
            "evidence_ref": provider_ref,
        }
        elapsed_component = {
            "actual_seconds": elapsed_seconds,
            "budget_seconds": (_legacy_performance_budget_ms(performance_budget) or 0.0) / 1000.0,
            "evidence_ref": performance_ref,
        }
        human_component = dict(human_review)
        human_component["actual_reviewer_hours"] = human_component["actual_reviewer_hours"] or 0.0
        human_component["budget_reviewer_hours"] = human_component["budget_reviewer_hours"] or 0.0

    ledger: dict[str, Any] = {
        "schema_version": (
            RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION
            if runtime_attempt_binding is not None
            else RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION
        ),
        "contract_id": (
            RUN_COST_PROPORTIONALITY_LEDGER_CONTRACT_ID
            if runtime_attempt_binding is not None
            else "policy_design_case.run_cost_proportionality_ledger.v1"
        ),
        "ledger_id": f"run-cost-ledger-{run_id}",
        "run_id": run_id,
        "authority_level": authority_level,
        "public_impact": public_impact,
        "runtime_performance_budget": runtime_component,
        "foundry_cost_model": foundry_component,
        "scientist_budget": scientist_component,
        "doe_search_budget": doe_component,
        "provider_cost": provider_component,
        "elapsed_time_budget": elapsed_component,
        "human_review_burden": human_component,
        "evidence_depth_budget": _evidence_depth_budget(
            case_payload,
            synthesis=synthesis,
            authority_level=authority_level,
            public_impact=public_impact,
            stopping_ref=_source_ref_from_mapping(synthesis_run_cost)
            or _source_ref_from_mapping(synthesis)
            or case_ref,
        ),
        "budget_change_records": list(_budget_change_records(case_payload)),
        "evidence_ref": evidence_ref
        if evidence_ref and _runtime_artifact_ref(evidence_ref)
        else case_ref,
        "runtime_event_ref": runtime_event_ref
        if runtime_event_ref and _runtime_event_ref(runtime_event_ref)
        else f"event://runtime/run-cost/{run_id}",
    }
    if is_v2:
        ledger["total_actual_cost_usd"] = total_actual_cost
        ledger["total_budget_usd"] = total_budget
        ledger["cost_measurement_status"] = _cost_measurement_coverage_status(
            cost_values,
            budget_values,
        )
        ledger["total_actual_cost_status"] = (
            "recomputed" if total_actual_cost is not None else "not_established"
        )
        ledger["total_budget_status"] = (
            "recomputed" if total_budget is not None else "not_established"
        )
    if job_id is not None:
        ledger["job_id"] = job_id
    if runtime_attempt_binding is not None:
        ledger["runtime_attempt_binding"] = _validate_runtime_attempt_binding(
            runtime_attempt_binding
        )

    proportionality = _proportionality_evidence_from_synthesis(
        synthesis_run_cost,
        fallback_ref=case_ref,
    )
    if proportionality is not None:
        ledger["proportionality_evidence"] = proportionality

    return validate_run_cost_proportionality_ledger(ledger)


_COMPONENT_FIELDS = {
    "runtime_performance_budget": "policy_design_run_cost_runtime_performance_budget_missing",
    "foundry_cost_model": "policy_design_run_cost_foundry_cost_model_missing",
    "scientist_budget": "policy_design_run_cost_scientist_budget_missing",
    "doe_search_budget": "policy_design_run_cost_doe_search_budget_missing",
    "provider_cost": "policy_design_run_cost_provider_cost_missing",
    "elapsed_time_budget": "policy_design_run_cost_elapsed_time_budget_missing",
    "human_review_burden": "policy_design_run_cost_human_review_burden_missing",
}
_MONETARY_COMPONENT_FIELDS = (
    "runtime_performance_budget",
    "foundry_cost_model",
    "scientist_budget",
    "doe_search_budget",
    "provider_cost",
)


def _versioned_cost_component(
    actual: float | None,
    budget: float | None,
    evidence_ref: str,
    **extra: object,
) -> dict[str, Any]:
    return {
        "actual_cost_usd": actual,
        "actual_cost_status": "recomputed" if actual is not None else "not_established",
        "budget_usd": budget,
        "budget_status": "recomputed" if budget is not None else "not_established",
        "evidence_ref": evidence_ref,
        **extra,
    }


def _versioned_time_component(
    *,
    actual_seconds: float | None,
    budget_seconds: float | None,
    evidence_ref: str,
) -> dict[str, Any]:
    return {
        "actual_seconds": actual_seconds,
        "actual_seconds_status": (
            "independently_reconciled" if actual_seconds is not None else "not_established"
        ),
        "budget_seconds": budget_seconds,
        "budget_seconds_status": "recomputed" if budget_seconds is not None else "not_established",
        "evidence_ref": evidence_ref,
    }


def _versioned_review_component(component: Mapping[str, Any]) -> dict[str, Any]:
    actual = component.get("actual_reviewer_hours")
    budget = component.get("budget_reviewer_hours")
    return {
        "actual_reviewer_hours": actual,
        "actual_reviewer_hours_status": ("recomputed" if actual is not None else "not_established"),
        "budget_reviewer_hours": budget,
        "budget_reviewer_hours_status": "recomputed" if budget is not None else "not_established",
        "evidence_ref": component["evidence_ref"],
        **(
            {"review_count": component["review_count"]}
            if component.get("review_count") is not None
            else {}
        ),
    }


_STOPPING_DECISIONS = frozenset({"stop", "stopped", "saturated", "closeout", "complete"})
_LOW_IMPACT_LABELS = frozenset({"low", "minor", "internal", "private", "limited"})


def _runtime_refs_from_quality_context(
    *,
    quality_evidence: Mapping[str, Any],
    case: Mapping[str, Any],
    job_payload: Mapping[str, Any] | None,
    run_payload: Mapping[str, Any] | None,
) -> dict[str, str]:
    refs: dict[str, str] = {}

    def visit(value: object) -> None:
        if isinstance(value, Mapping):
            for raw_key, raw_value in value.items():
                key = str(raw_key)
                if key.endswith("_ref") and _runtime_artifact_ref(raw_value):
                    refs.setdefault(key, str(raw_value))
                visit(raw_value)
        elif isinstance(value, Sequence) and not isinstance(value, str):
            for item in value:
                visit(item)

    visit(job_payload or {})
    visit(run_payload or {})
    visit({"policy_design_case": case})
    visit(quality_evidence)
    return refs


def _source_ref(
    refs: Mapping[str, str],
    keys: Sequence[str],
    *,
    run_id: str,
    slug: str,
) -> str:
    for key in keys:
        value = refs.get(key)
        if _runtime_artifact_ref(value):
            return value
    return f"artifact://runtime-quality/run-cost/{_artifact_slug(run_id)}/{slug}"


def _source_ref_from_mapping(value: object) -> str | None:
    if not isinstance(value, Mapping):
        return None
    for key in (
        "cost_evidence_ref",
        "stopping_rule_result_ref",
        "evidence_ref",
        "cas_ref",
        "artifact_ref",
    ):
        ref = _text(value.get(key))
        if ref and _runtime_artifact_ref(ref):
            return ref
    return None


def _default_public_impact(authority_level: str, canary_kind: str | None) -> str:
    label = _normalized_label(canary_kind) or authority_level
    if label in {"production", "governed"}:
        return "high"
    if label == "research":
        return "medium"
    return "low"


def _effective_authority_level(case: Mapping[str, Any], *, canary_kind: str | None) -> str:
    """Prefer the effective profile carried by the selected case source."""
    effective = case.get("effective_execution_profile")
    if isinstance(effective, Mapping):
        label = _normalized_label_from_value(effective, keys=_AUTHORITY_LABEL_KEYS)
        if label:
            return label
    elif _text(effective) is not None:
        return _normalized_label(effective)
    return _first_normalized_label_from_values(
        (
            case.get("authority_level"),
            case.get("authority_profile"),
            case.get("profile_metadata"),
            case.get("profile"),
            canary_kind,
            "research",
        ),
        keys=_AUTHORITY_LABEL_KEYS,
    )


def _performance_budget_from_context(
    *,
    quality_evidence: Mapping[str, Any],
    job_payload: Mapping[str, Any] | None,
    run_payload: Mapping[str, Any] | None,
) -> tuple[Mapping[str, Any], str]:
    for candidate, source in (
        (_nested_get(job_payload, "canary_performance_budget"), "canary_performance_budget"),
        (_nested_get(run_payload, "canary_performance_budget"), "canary_performance_budget"),
        (quality_evidence.get("canary_performance_budget"), "canary_performance_budget"),
        (_nested_get(job_payload, "run_performance_summary"), "run_performance_summary"),
        (_nested_get(run_payload, "run_performance_summary"), "run_performance_summary"),
        (quality_evidence.get("run_performance_summary"), "run_performance_summary"),
    ):
        if isinstance(candidate, Mapping):
            return candidate, source
    return {}, "missing"


def _performance_actual_ms(performance_budget: Mapping[str, Any]) -> float | None:
    for row in _rows(performance_budget.get("phase_budgets")):
        if row.get("phase") == "control.job_total":
            return _first_number(row, ("observed_duration_ms", "duration_ms"))
    return None


def _legacy_performance_actual_ms(performance_budget: Mapping[str, Any]) -> float:
    rows = _rows(performance_budget.get("phase_budgets"))
    row_total = sum(
        _first_number(
            row,
            ("observed_duration_ms", "duration_ms", "elapsed_ms", "latency_ms", "actual_ms"),
        )
        or 0.0
        for row in rows
    )
    if row_total:
        return row_total
    return (
        _first_number(
            performance_budget,
            ("observed_duration_ms", "duration_ms", "elapsed_ms", "latency_ms", "actual_ms"),
        )
        or 0.0
    )


def _performance_budget_ms(performance_budget: Mapping[str, Any]) -> float | None:
    for row in _rows(performance_budget.get("phase_budgets")):
        if row.get("phase") == "control.job_total":
            return _first_number(row, ("budget_ms", "max_duration_ms"))
    return _first_number(performance_budget, ("budget_ms", "max_duration_ms"))


def _legacy_performance_budget_ms(performance_budget: Mapping[str, Any]) -> float:
    rows = _rows(performance_budget.get("phase_budgets"))
    row_total = sum(_first_number(row, ("budget_ms", "max_duration_ms")) or 0.0 for row in rows)
    if row_total:
        return row_total
    return _first_number(performance_budget, ("budget_ms", "max_duration_ms")) or 0.0


def _performance_source_attempt_bound(
    performance_budget: Mapping[str, Any],
    *,
    runtime_attempt_binding: Mapping[str, Any],
    owner_case_ref: artifacts.ArtifactRef | None,
) -> bool:
    """Return whether selected timing is bound to this exact verified attempt."""
    try:
        validated = validate_canary_performance_budget_payload(performance_budget)
    except ValueError as exc:
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_contract_mismatch",
            "Selected performance source does not match the canonical v2 contract.",
            "source_refs.runtime_performance_budget",
        ) from exc
    source_binding = validated["runtime_binding"]
    owner = _validate_runtime_attempt_binding(runtime_attempt_binding)
    if (
        source_binding.get("job_id") not in {None, owner["job_id"]}
        or source_binding.get("run_id") not in {None, owner["run_id"]}
        or source_binding.get("core_run_id") not in {None, owner["core_run_id"]}
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_performance_source_binding_mismatch",
            "Selected performance source job/run differs from the verified owner source.",
            "source_refs.runtime_performance_budget",
        )
    if source_binding["binding_status"] == "not_established":
        return False
    if (
        type(owner_case_ref) is not artifacts.ArtifactRef
        or owner_case_ref.manifest_profile_sha256 is None
    ):
        return False
    try:
        source_owner_case_ref = artifacts.ArtifactRef.model_validate(
            source_binding["owner_case_ref"]
        )
    except (TypeError, ValueError):
        return False
    if (
        source_binding["job_id"] != owner["job_id"]
        or source_binding["run_id"] != owner["run_id"]
        or source_binding["core_run_id"] != owner["core_run_id"]
        or source_binding["attempt"] != owner["attempt"]
        or source_owner_case_ref != owner_case_ref
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_performance_source_binding_mismatch",
            "Selected performance source does not match the verified owner attempt and case ref.",
            "source_refs.runtime_performance_budget",
        )
    return True


def _selected_wall_duration_ms(
    *,
    job_payload: Mapping[str, Any] | None,
    run_payload: Mapping[str, Any] | None,
) -> float | None:
    """Return wall duration only from a start/finish pair in one runtime record."""

    for payload in (job_payload, run_payload):
        if not isinstance(payload, Mapping):
            continue
        started_at = _timestamp(
            _nested_get(payload, "started_at")
            or _nested_get(payload, "created_at")
            or _nested_get(payload, "submitted_at")
        )
        finished_at = _timestamp(
            _nested_get(payload, "finished_at") or _nested_get(payload, "completed_at")
        )
        if started_at is not None and finished_at is not None:
            return max(0.0, (finished_at - started_at).total_seconds() * 1000.0)
    return None


def _selected_canary_job_total_duration_ms(
    *,
    job_payload: Mapping[str, Any] | None,
    run_payload: Mapping[str, Any] | None,
) -> float | None:
    """Read the same submitted-to-terminal interval used by canary `control.job_total`."""
    for payload in (job_payload, run_payload):
        if not isinstance(payload, Mapping):
            continue
        submitted_at = _timestamp(
            _nested_get(payload, "submitted_at")
            or _nested_get(payload, "created_at")
            or _nested_get(payload, "queued_at")
        )
        finished_at = _timestamp(
            _nested_get(payload, "finished_at")
            or _nested_get(payload, "completed_at")
            or _nested_get(payload, "ended_at")
        )
        if submitted_at is not None and finished_at is not None:
            return max(0.0, (finished_at - submitted_at).total_seconds() * 1000.0)
    return None


def _foundry_cost_usd(quality_evidence: Mapping[str, Any]) -> float | None:
    report = quality_evidence.get("foundry_method_report")
    if not isinstance(report, Mapping):
        return None
    methods = _rows(report.get("selected_methods") or report.get("methods"))
    keys = ("actual_cost_usd", "cost_usd", "compute_cost_usd")
    if methods:
        method_costs = [_first_number(method, keys) for method in methods]
        if all(cost is not None for cost in method_costs):
            return sum(cost for cost in method_costs if cost is not None)
    return _first_number(_mapping(report.get("cost_model")), keys)


def _report_budget_usd(report: object) -> float | None:
    if not isinstance(report, Mapping):
        return None
    keys = ("budget_usd", "max_cost_usd", "reserved_budget_usd", "cost_budget_usd")
    budget = _first_number(report, keys)
    if budget is not None:
        return budget
    budget = _first_number(_mapping(report.get("cost_model")), keys)
    if budget is not None:
        return budget
    methods = _rows(report.get("selected_methods") or report.get("methods"))
    if not methods:
        return None
    method_budgets = [_first_number(method, keys) for method in methods]
    if any(value is None for value in method_budgets):
        return None
    return sum(value for value in method_budgets if value is not None)


def _scientist_budget_component(
    case: Mapping[str, Any],
    *,
    synthesis_run_cost: Mapping[str, Any],
    evidence_ref: str,
) -> dict[str, Any]:
    budget = _first_number(case, ("scientist_budget_usd", "scientist_max_cost_usd"))
    if budget is None:
        budget = _first_number(
            _nested_get(case, "scientist_budget"), ("budget_usd", "max_cost_usd")
        )
    actual = _first_number(case, ("scientist_actual_cost_usd", "scientist_cost_usd"))
    if actual is None:
        actual = _first_number(
            _nested_get(case, "scientist_budget"), ("actual_cost_usd", "cost_usd")
        )
    return {
        "actual_cost_usd": actual,
        "budget_usd": budget,
        "observed_marginal_cost_usd": _first_number(
            synthesis_run_cost,
            ("marginal_cost_usd",),
        ),
        "evidence_ref": evidence_ref,
    }


def _doe_search_budget_component(
    case: Mapping[str, Any],
    *,
    evidence_ref: str,
) -> dict[str, Any]:
    multiverse_rows = [
        *_rows(case.get("multiverse_specification_curves")),
        *_rows(case.get("specification_curves")),
        *_rows(case.get("search_budget_records")),
        *_rows(case.get("doe_search_budget_records")),
    ]
    return {
        "actual_cost_usd": _complete_explicit_row_sum(
            multiverse_rows,
            ("actual_cost_usd", "cost_usd"),
        ),
        "budget_usd": _complete_explicit_row_sum(
            multiverse_rows,
            ("budget_usd", "max_cost_usd", "reserved_budget_usd"),
        ),
        "observed_search_record_count": len(multiverse_rows),
        "evidence_ref": evidence_ref,
    }


def _complete_explicit_row_sum(
    rows: Sequence[Mapping[str, Any]], keys: Sequence[str]
) -> float | None:
    if not rows:
        return None
    values = [_first_number(row, keys) for row in rows]
    if any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def _provider_cost_usd(
    *,
    quality_evidence: Mapping[str, Any],
    job_payload: Mapping[str, Any] | None,
    run_payload: Mapping[str, Any] | None,
) -> float | None:
    ledger_cost = _provider_ledger_cost_usd(quality_evidence.get("provider_model_quality_ledger"))
    if ledger_cost is not None:
        return ledger_cost
    return _complete_explicit_row_sum(
        _llm_model_variants(job_payload=job_payload, run_payload=run_payload),
        ("actual_cost_usd", "cost_usd"),
    )


def _provider_budget_usd(
    *,
    quality_evidence: Mapping[str, Any],
    job_payload: Mapping[str, Any] | None,
    run_payload: Mapping[str, Any] | None,
) -> float | None:
    ledger = quality_evidence.get("provider_model_quality_ledger")
    budget_keys = ("budget_usd", "max_cost_usd", "reserved_budget_usd")
    budget = _first_number(_mapping(ledger), budget_keys)
    if budget is not None:
        return budget
    entries = _rows(_mapping(ledger).get("entries"))
    entry_budgets = [_first_number(entry, budget_keys) for entry in entries]
    if entries and all(value is not None for value in entry_budgets):
        return sum(value for value in entry_budgets if value is not None)
    budget = _first_number(_mapping(_mapping(ledger).get("summary")), budget_keys)
    if budget is not None:
        return budget
    return _complete_explicit_row_sum(
        _llm_model_variants(job_payload=job_payload, run_payload=run_payload), budget_keys
    )


def _provider_ledger_cost_usd(ledger: object) -> float | None:
    if not isinstance(ledger, Mapping):
        return None
    entries = _rows(ledger.get("entries"))
    entry_values: list[float | None] = []
    for entry in entries:
        entry_cost = _first_number(_mapping(entry.get("metrics")), ("cost_usd_total",))
        if entry_cost is None:
            entry_cost = _first_number(entry, ("actual_cost_usd", "cost_usd"))
        entry_values.append(entry_cost)
    if entries and all(cost is not None for cost in entry_values):
        return sum(cost for cost in entry_values if cost is not None)
    summary_cost = _first_number(_mapping(ledger.get("summary")), ("cost_usd_total",))
    if summary_cost is not None:
        return summary_cost
    observations = _rows(ledger.get("observations"))
    return _complete_explicit_row_sum(
        observations,
        ("actual_cost_usd", "cost_usd"),
    )


def _llm_model_variants(
    *,
    job_payload: Mapping[str, Any] | None,
    run_payload: Mapping[str, Any] | None,
) -> list[Mapping[str, Any]]:
    variants: list[Mapping[str, Any]] = []
    for payload in (job_payload, run_payload):
        value = _nested_get(payload, "llm_model_variants")
        variants.extend(_rows(value))
    return variants


def _human_review_burden_component(
    quality_evidence: Mapping[str, Any],
    *,
    evidence_ref: str,
) -> dict[str, Any]:
    report = _mapping(quality_evidence.get("human_review_calibration"))
    burden = _mapping(report.get("reviewer_burden"))
    summary = _mapping(report.get("summary"))
    actual_hours = _first_number(
        burden,
        (
            "actual_reviewer_hours",
            "reviewer_hours",
            "actual_hours",
            "human_review_hours",
        ),
    )
    if actual_hours is None:
        actual_hours = _first_number(summary, ("actual_reviewer_hours", "human_review_hours"))
    return {
        "actual_reviewer_hours": actual_hours,
        "budget_reviewer_hours": _first_number(
            burden,
            ("budget_reviewer_hours", "reviewer_hours_budget", "budget_hours"),
        ),
        "review_count": _first_number(summary, ("review_count",)),
        "evidence_ref": evidence_ref,
    }


def _evidence_depth_budget(
    case: Mapping[str, Any],
    *,
    synthesis: Mapping[str, Any],
    authority_level: str,
    public_impact: str,
    stopping_ref: str,
) -> dict[str, Any]:
    saturation = _mapping(synthesis.get("information_saturation"))
    observed_heterogeneity = (
        saturation.get("observed_heterogeneity")
        or synthesis.get("observed_heterogeneity")
        or case.get("observed_heterogeneity")
        or "moderate"
    )
    effective_count = _effective_independent_evidence_count(
        case,
        synthesis=synthesis,
    )
    required_count = _required_independent_count(
        authority_level=authority_level,
        public_impact=public_impact,
        observed_heterogeneity=observed_heterogeneity,
    )
    return {
        "authority_level": authority_level,
        "public_impact": public_impact,
        "observed_heterogeneity": observed_heterogeneity,
        "effective_independent_evidence_count": effective_count,
        "minimum_effective_independent_evidence_count": required_count,
        "stopping_rule": synthesis.get("stopping_rule")
        or saturation.get("stopping_rule")
        or "stop after runtime quality evidence budget is saturated",
        "stopping_decision": synthesis.get("stopping_decision")
        or saturation.get("stopping_decision")
        or "stop",
        "stopping_rule_result_ref": stopping_ref,
    }


def _effective_independent_evidence_count(
    case: Mapping[str, Any],
    *,
    synthesis: Mapping[str, Any],
) -> int:
    count_fields = ("effective_independent_evidence_count", "effective_independent_count")
    for source in (synthesis, case):
        for field in count_fields:
            if field in source:
                return _required_int(
                    source[field],
                    "evidence_depth_budget.effective_independent_evidence_count",
                    "policy_design_run_cost_evidence_depth_effective_count_missing",
                )
    evidence_lines = _rows(case.get("evidence_lines"))
    if evidence_lines:
        return len(
            {
                _text(line.get("source_ref") or line.get("evidence_ref") or line.get("line_id"))
                for line in evidence_lines
                if _text(line.get("source_ref") or line.get("evidence_ref") or line.get("line_id"))
            }
        )
    raise RunCostProportionalityError(
        "policy_design_run_cost_evidence_depth_not_established",
        "No evidence-depth count or evidence lines were available to the cost projection.",
        "evidence_depth_budget.effective_independent_evidence_count",
    )


def _proportionality_evidence_from_synthesis(
    synthesis_run_cost: Mapping[str, Any],
    *,
    fallback_ref: str,
) -> dict[str, Any] | None:
    if not synthesis_run_cost:
        return None
    rationale = _text(
        synthesis_run_cost.get("proportionality_rationale") or synthesis_run_cost.get("rationale")
    )
    if rationale is None:
        return None
    evidence_ref = _source_ref_from_mapping(synthesis_run_cost) or fallback_ref
    status = _text(synthesis_run_cost.get("status") or synthesis_run_cost.get("decision"))
    if status is None:
        raise RunCostProportionalityError(
            "policy_design_run_cost_proportionality_status_missing",
            "A proportionality rationale needs an explicit source status.",
            "proportionality_evidence.status",
        )
    return {
        "status": status,
        "rationale": rationale,
        "evidence_ref": evidence_ref,
    }


def _best_synthesis_report(case: Mapping[str, Any]) -> Mapping[str, Any]:
    for key in ("synthesis_reports", "evidence_synthesis_reports", "synthesis_report"):
        value = case.get(key)
        if isinstance(value, Mapping):
            return value
        for row in _rows(value):
            return row
    return {}


def _budget_change_records(case: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    rows: list[Mapping[str, Any]] = []
    for key in ("budget_change_records", "budget_change_record", "budget_overrun_approvals"):
        value = case.get(key)
        if isinstance(value, Mapping):
            rows.append(value)
        else:
            rows.extend(_rows(value))
    return tuple(rows)


def _rows(value: object) -> list[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, Sequence) and not isinstance(value, str):
        return [item for item in value if isinstance(item, Mapping)]
    return []


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _nested_get(payload: object, key: str) -> object | None:
    if isinstance(payload, Mapping):
        if key in payload:
            return payload[key]
        for value in payload.values():
            found = _nested_get(value, key)
            if found is not None:
                return found
    elif isinstance(payload, Sequence) and not isinstance(payload, str):
        for value in payload:
            found = _nested_get(value, key)
            if found is not None:
                return found
    return None


def _first_number(mapping: object, keys: Sequence[str]) -> float | None:
    if not isinstance(mapping, Mapping):
        return None
    for key in keys:
        number = _coerce_number(mapping.get(key))
        if number is not None:
            return number
    return None


def _sum_numeric_keys(value: object, keys: Sequence[str]) -> float:
    return _sum_explicit_numeric_keys(value, keys) or 0.0


def _sum_explicit_numeric_keys(value: object, keys: Sequence[str]) -> float | None:
    if isinstance(value, Mapping):
        direct_value = _first_number(value, keys)
        if direct_value is not None:
            return direct_value
        child_values: list[float] = []
        for raw_value in value.values():
            if isinstance(raw_value, Mapping | Sequence) and not isinstance(raw_value, str):
                child_value = _sum_explicit_numeric_keys(raw_value, keys)
                if child_value is not None:
                    child_values.append(child_value)
        return sum(child_values) if child_values else None
    elif isinstance(value, Sequence) and not isinstance(value, str):
        child_values = [
            child_value
            for item in value
            if (child_value := _sum_explicit_numeric_keys(item, keys)) is not None
        ]
        return sum(child_values) if child_values else None
    return None


def _coerce_number(value: object) -> float | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = _text(value)
    if text is None:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _artifact_slug(value: object) -> str:
    text = _text(value) or "unknown"
    return "".join(char if char.isalnum() or char in {"-", "_"} else "-" for char in text)


def _require_recomputed_total(
    record: Mapping[str, Any], field: str, expected: float | None
) -> None:
    if field not in record:
        raise RunCostProportionalityError(
            "policy_design_run_cost_measurement_status_mismatch",
            f"V2 run-cost ledger must explicitly carry {field}.",
            field,
        )
    raw = record.get(field)
    if expected is None:
        if raw is None:
            return
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_recomputation_mismatch",
            f"V2 ledger {field} must be null when its component total is not established.",
            field,
        )
    try:
        actual = float(raw) if not isinstance(raw, bool) and isinstance(raw, int | float) else None
    except OverflowError:
        actual = None
    if actual is None or not math.isfinite(actual) or actual != expected:
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_recomputation_mismatch",
            f"V2 ledger {field} differs from its finite numeric component recomputation.",
            field,
        )


def _cost_measurement_coverage_status(
    actual_values: Sequence[float | None],
    budget_values: Sequence[float | None],
) -> str:
    """Classify monetary coverage from recomputed component actuals and budgets."""
    actual_complete = all(value is not None for value in actual_values)
    budget_complete = all(value is not None for value in budget_values)
    if actual_complete and budget_complete:
        return "complete"
    if any(value is not None for value in (*actual_values, *budget_values)):
        return "partial"
    return "not_established"


def _require_measurement_status(record: Mapping[str, Any], field: str, expected: str) -> None:
    if record.get(field) != expected:
        raise RunCostProportionalityError(
            "policy_design_run_cost_measurement_status_mismatch",
            f"V2 ledger {field} must be {expected!r} for its recomputed inputs.",
            field,
        )


def _validate_cost_component(
    value: object,
    *,
    field: str,
    code: str,
    versioned_partial: bool = False,
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not value:
        raise RunCostProportionalityError(
            code,
            f"Run-cost proportionality ledger must include non-empty {field}.",
            field,
        )
    row = dict(value)
    evidence_ref = _required_text(
        row.get("evidence_ref")
        or row.get("cas_ref")
        or row.get("source_ref")
        or row.get("report_ref"),
        "evidence_ref",
        f"{code}_ref_missing",
    )
    if not _runtime_artifact_ref(evidence_ref):
        raise RunCostProportionalityError(
            f"{code}_ref_invalid",
            f"Run-cost component {field} must cite a runtime artifact ref.",
            f"{field}.evidence_ref",
        )
    row["evidence_ref"] = evidence_ref
    if versioned_partial:
        measurement_keys = {
            "runtime_performance_budget": (
                ("actual_cost_usd", "actual_cost_status"),
                ("budget_usd", "budget_status"),
            ),
            "foundry_cost_model": (
                ("actual_cost_usd", "actual_cost_status"),
                ("budget_usd", "budget_status"),
            ),
            "scientist_budget": (
                ("actual_cost_usd", "actual_cost_status"),
                ("budget_usd", "budget_status"),
            ),
            "doe_search_budget": (
                ("actual_cost_usd", "actual_cost_status"),
                ("budget_usd", "budget_status"),
            ),
            "provider_cost": (
                ("actual_cost_usd", "actual_cost_status"),
                ("budget_usd", "budget_status"),
            ),
            "elapsed_time_budget": (
                ("actual_seconds", "actual_seconds_status"),
                ("budget_seconds", "budget_seconds_status"),
            ),
            "human_review_burden": (
                ("actual_reviewer_hours", "actual_reviewer_hours_status"),
                ("budget_reviewer_hours", "budget_reviewer_hours_status"),
            ),
        }[field]
        for amount_key, status_key in measurement_keys:
            amount = row.get(amount_key)
            if isinstance(amount, bool):
                raise RunCostProportionalityError(
                    "policy_design_run_cost_number_invalid",
                    "Run-cost numeric fields must be finite non-negative numbers or null.",
                    f"{field}.{amount_key}",
                )
            normalized_amount = _optional_float(amount)
            established_status = (
                "independently_reconciled"
                if field == "elapsed_time_budget" and amount_key == "actual_seconds"
                else "recomputed"
            )
            expected_status = (
                established_status if normalized_amount is not None else "not_established"
            )
            if row.get(status_key) != expected_status:
                raise RunCostProportionalityError(
                    "policy_design_run_cost_measurement_status_mismatch",
                    f"Run-cost field {field}.{amount_key} status does not match its value.",
                    f"{field}.{status_key}",
                )
            row[amount_key] = normalized_amount
            row[status_key] = expected_status
    return row


def _validate_evidence_depth_budget(
    value: object,
    *,
    authority_level: str,
    public_impact: str,
    typed_blockers: tuple[Mapping[str, Any], ...],
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not value:
        raise RunCostProportionalityError(
            "policy_design_run_cost_evidence_depth_budget_missing",
            "Run-cost ledger must include evidence_depth_budget.",
            "evidence_depth_budget",
        )
    row = dict(value)
    row_authority = _normalized_label(row.get("authority_level")) or authority_level
    row_impact = _normalized_label(row.get("public_impact")) or public_impact
    row["authority_level"] = row_authority
    row["public_impact"] = row_impact
    row["observed_heterogeneity"] = _heterogeneity_label(row.get("observed_heterogeneity"))
    effective_count = _required_int(
        row.get("effective_independent_evidence_count", row.get("effective_independent_count")),
        "evidence_depth_budget.effective_independent_evidence_count",
        "policy_design_run_cost_evidence_depth_effective_count_missing",
    )
    declared_minimum = _optional_int(
        row.get("minimum_effective_independent_evidence_count")
        or row.get("minimum_effective_independent_count")
    )
    required_count = max(
        declared_minimum or 0,
        _required_independent_count(
            authority_level=row_authority,
            public_impact=row_impact,
            observed_heterogeneity=row.get("observed_heterogeneity"),
        ),
    )
    row["effective_independent_evidence_count"] = effective_count
    row["minimum_effective_independent_evidence_count"] = declared_minimum or required_count
    row["required_effective_independent_evidence_count"] = required_count
    row["stopping_rule"] = _required_text(
        row.get("stopping_rule") or row.get("stop_when") or row.get("stopping_rule_id"),
        "stopping_rule",
        "policy_design_run_cost_stopping_rule_missing",
    )
    stopping_decision = _normalized_label(
        _required_text(
            row.get("stopping_decision") or row.get("decision"),
            "stopping_decision",
            "policy_design_run_cost_stopping_decision_missing",
        )
    )
    row["stopping_decision"] = stopping_decision
    stopping_ref = _text(
        row.get("stopping_rule_result_ref")
        or row.get("stopping_evidence_ref")
        or row.get("evidence_ref")
    )
    if stopping_decision in _STOPPING_DECISIONS and not stopping_ref and not typed_blockers:
        raise RunCostProportionalityError(
            "policy_design_run_cost_stopping_rule_ref_missing",
            "Stopping decisions must cite a stopping-rule result ref.",
            "evidence_depth_budget.stopping_rule_result_ref",
        )
    if (
        stopping_decision in _STOPPING_DECISIONS
        and effective_count < required_count
        and not typed_blockers
    ):
        raise RunCostProportionalityError(
            "policy_design_run_cost_evidence_depth_under_budget",
            (
                "Stopped run has less effective independent evidence than the "
                "authority, public-impact, and heterogeneity budget requires."
            ),
            "evidence_depth_budget.effective_independent_evidence_count",
        )
    if stopping_ref:
        if not _runtime_artifact_ref(stopping_ref):
            raise RunCostProportionalityError(
                "policy_design_run_cost_stopping_rule_ref_invalid",
                "Stopping-rule result ref must be a runtime artifact ref.",
                "evidence_depth_budget.stopping_rule_result_ref",
            )
        row["stopping_rule_result_ref"] = stopping_ref
    return row


def _validate_optional_proportionality_evidence(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or not value:
        return None
    row = dict(value)
    status = _normalized_label(
        _required_text(
            row.get("status") or row.get("decision"),
            "status",
            "policy_design_run_cost_proportionality_status_missing",
        )
    )
    if status not in {"proportional", "accepted", "approved", "pass", "passed"}:
        raise RunCostProportionalityError(
            "policy_design_run_cost_proportionality_status_invalid",
            "Proportionality evidence must be proportional, accepted, approved, or pass.",
            "proportionality_evidence.status",
        )
    row["status"] = status
    row["rationale"] = _required_text(
        row.get("rationale") or row.get("proportionality_rationale"),
        "rationale",
        "policy_design_run_cost_proportionality_rationale_missing",
    )
    evidence_ref = _required_text(
        row.get("evidence_ref") or row.get("cas_ref"),
        "evidence_ref",
        "policy_design_run_cost_proportionality_evidence_ref_missing",
    )
    if not _runtime_artifact_ref(evidence_ref):
        raise RunCostProportionalityError(
            "policy_design_run_cost_proportionality_evidence_ref_invalid",
            "Proportionality evidence must cite a runtime artifact ref.",
            "proportionality_evidence.evidence_ref",
        )
    row["evidence_ref"] = evidence_ref
    return row


def _valid_blockers_from_record(record: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    blockers: list[Mapping[str, Any]] = []
    for key in (
        "blockers",
        "runtime_blockers",
        "run_cost_blockers",
        "evidence_depth_blockers",
        "run_cost_proportionality_blockers",
    ):
        value = record.get(key)
        if isinstance(value, Mapping):
            candidate_values: Iterable[object] = (value,)
        elif isinstance(value, Sequence) and not isinstance(value, str):
            candidate_values = value
        else:
            candidate_values = ()
        for candidate in candidate_values:
            if isinstance(candidate, Mapping):
                blockers.append(validate_run_cost_proportionality_blocker(candidate))
    return tuple(blockers)


def _has_accepted_budget_change(record: Mapping[str, Any]) -> bool:
    for key in ("budget_change_records", "budget_change_record", "budget_overrun_approvals"):
        value = record.get(key)
        if isinstance(value, Mapping):
            rows: Iterable[object] = (value,)
        elif isinstance(value, Sequence) and not isinstance(value, str):
            rows = value
        else:
            rows = ()
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            status = _normalized_label(row.get("status") or row.get("decision"))
            evidence_ref = _text(row.get("evidence_ref") or row.get("cas_ref"))
            runtime_event_ref = _text(row.get("runtime_event_ref"))
            if (
                status in {"accepted", "approved", "pass", "passed"}
                and _runtime_artifact_ref(evidence_ref)
                and _runtime_event_ref(runtime_event_ref)
            ):
                return True
    return False


def _required_independent_count(
    *,
    authority_level: str,
    public_impact: str,
    observed_heterogeneity: object,
) -> int:
    authority_min = {
        "exploratory": 1,
        "draft": 1,
        "research": 1,
        "governed": 2,
        "production": 3,
    }.get(authority_level, 2)
    impact_min = {
        "none": 1,
        "internal": 1,
        "low": 1,
        "minor": 1,
        "limited": 1,
        "medium": 2,
        "moderate": 2,
        "high": 3,
        "critical": 4,
        "severe": 4,
    }.get(public_impact, 2)
    return max(authority_min, impact_min) + _heterogeneity_bump(observed_heterogeneity)


def _heterogeneity_bump(value: object) -> int:
    if isinstance(value, Mapping):
        i_squared = _optional_float(value.get("i_squared"))
        if i_squared is not None:
            if i_squared >= 0.75:
                return 2
            if i_squared >= 0.5:
                return 1
        value = value.get("interpretation") or value.get("level") or value.get("status")
    label = _normalized_label(value)
    if label in {"severe", "very_high"}:
        return 2
    if label in {"high", "substantial"}:
        return 1
    return 0


def _heterogeneity_label(value: object) -> object:
    if isinstance(value, Mapping):
        return dict(value)
    return _normalized_label(value) or "not_reported"


def _is_low_impact(public_impact: str) -> bool:
    return public_impact in _LOW_IMPACT_LABELS


def _high_cost_low_impact_threshold_exceeded(
    *,
    total_actual_cost_usd: float,
    elapsed_seconds: float,
    human_review_hours: float,
) -> bool:
    return (
        total_actual_cost_usd >= HIGH_COST_LOW_IMPACT_COST_USD
        or elapsed_seconds >= HIGH_COST_LOW_IMPACT_ELAPSED_SECONDS
        or human_review_hours >= HIGH_COST_LOW_IMPACT_REVIEW_HOURS
    )


def _component_cost_usd(component: Mapping[str, Any]) -> float:
    return _first_numeric(
        component,
        ("actual_cost_usd", "actual_usd", "cost_usd", "spent_usd"),
    )


def _component_budget_usd(component: Mapping[str, Any]) -> float:
    return _first_numeric(
        component,
        ("budget_usd", "max_cost_usd", "reserved_budget_usd", "budgeted_usd"),
    )


def _component_seconds(component: Mapping[str, Any]) -> float:
    seconds = _first_numeric(component, ("actual_seconds", "elapsed_seconds", "seconds"))
    if seconds:
        return seconds
    milliseconds = _first_numeric(component, ("actual_ms", "elapsed_ms", "duration_ms"))
    return milliseconds / 1000.0 if milliseconds else 0.0


def _component_hours(component: Mapping[str, Any]) -> float:
    return _first_numeric(
        component,
        (
            "actual_reviewer_hours",
            "reviewer_hours",
            "actual_hours",
            "human_review_hours",
        ),
    )


def _first_numeric(mapping: Mapping[str, Any], keys: Sequence[str]) -> float:
    for key in keys:
        value = _optional_float(mapping.get(key))
        if value is not None:
            return value
    return 0.0


def _required_text(value: object, field: str, code: str) -> str:
    text = _text(value)
    if text is None:
        raise RunCostProportionalityError(
            code,
            f"Run-cost proportionality ledger must include {field}.",
            field,
        )
    return text


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalized_label(value: object) -> str:
    text = _text(value)
    return text.casefold().replace("-", "_") if text is not None else ""


def _first_normalized_label_from_values(
    values: Iterable[object],
    *,
    keys: Sequence[str],
) -> str:
    for value in values:
        label = _normalized_label_from_value(value, keys=keys)
        if label:
            return label
    return ""


def _required_normalized_label_from_values(
    values: Iterable[object],
    *,
    keys: Sequence[str],
    field: str,
    code: str,
) -> str:
    label = _first_normalized_label_from_values(values, keys=keys)
    if not label:
        raise RunCostProportionalityError(
            code,
            f"Run-cost proportionality ledger must include non-empty {field}.",
            field,
        )
    return label


def _normalized_label_from_value(value: object, *, keys: Sequence[str]) -> str:
    text = _label_text_from_value(value, keys=keys)
    return text.casefold().replace("-", "_") if text is not None else ""


def _label_text_from_value(value: object, *, keys: Sequence[str]) -> str | None:
    if isinstance(value, Mapping):
        for key in keys:
            if key in value:
                text = _label_text_from_value(value[key], keys=keys)
                if text:
                    return text
        return None
    return _text(value)


def _optional_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RunCostProportionalityError(
            "policy_design_run_cost_number_invalid",
            "Run-cost numeric fields must be finite numbers.",
        ) from exc
    if not math.isfinite(number) or number < 0:
        raise RunCostProportionalityError(
            "policy_design_run_cost_number_invalid",
            "Run-cost numeric fields must be finite non-negative numbers.",
        )
    return number


def _required_int(value: object, field: str, code: str) -> int:
    number = None if isinstance(value, bool) else _optional_float(value)
    if number is None or int(number) != number:
        raise RunCostProportionalityError(
            code,
            "Run-cost evidence-depth counts must be non-negative integers.",
            field,
        )
    return int(number)


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    number = _optional_float(value)
    if number is None or int(number) != number:
        raise RunCostProportionalityError(
            "policy_design_run_cost_integer_invalid",
            "Run-cost evidence-depth counts must be non-negative integers.",
        )
    return int(number)


def _runtime_artifact_ref(value: object) -> bool:
    text = _text(value)
    if text is None or text.startswith(("/", "./", "../", "~", "file://", "repo://")):
        return False
    if text.startswith("sha256:"):
        digest = text.removeprefix("sha256:")
        return len(digest) == 64 and all(char in "0123456789abcdefABCDEF" for char in digest)
    if text.startswith("cas://sha256/"):
        digest = text.removeprefix("cas://sha256/")
        return len(digest) == 64 and all(char in "0123456789abcdefABCDEF" for char in digest)
    return text.startswith("artifact://")


def _run_cost_source_bindings(
    record: Mapping[str, Any],
) -> tuple[tuple[str, str], ...]:
    bindings: list[tuple[str, str]] = []
    evidence_ref = _text(record.get("evidence_ref") or record.get("cas_ref"))
    if evidence_ref is None:
        raise RunCostProportionalityError(
            "policy_design_run_cost_evidence_ref_missing",
            "Persisted run-cost ledgers require their own evidence ref.",
            "evidence_ref",
        )
    bindings.append(("ledger", evidence_ref))
    for role in (
        "runtime_performance_budget",
        "foundry_cost_model",
        "scientist_budget",
        "doe_search_budget",
        "provider_cost",
        "elapsed_time_budget",
        "human_review_burden",
    ):
        component = record.get(role)
        ref = (
            _text(component.get("evidence_ref") or component.get("cas_ref"))
            if isinstance(component, Mapping)
            else None
        )
        if ref is None:
            raise RunCostProportionalityError(
                "policy_design_run_cost_source_ref_missing",
                f"Persisted run-cost field {role!r} has no evidence ref.",
                role,
            )
        bindings.append((role, ref))

    evidence_depth = record.get("evidence_depth_budget")
    stopping_ref = (
        _text(
            evidence_depth.get("stopping_rule_result_ref")
            or evidence_depth.get("stopping_evidence_ref")
            or evidence_depth.get("evidence_ref")
        )
        if isinstance(evidence_depth, Mapping)
        else None
    )
    if stopping_ref is not None:
        bindings.append(("evidence_depth_budget", stopping_ref))
    proportionality = record.get("proportionality_evidence")
    proportionality_ref = (
        _text(proportionality.get("evidence_ref") or proportionality.get("cas_ref"))
        if isinstance(proportionality, Mapping)
        else None
    )
    if proportionality_ref is not None:
        bindings.append(("proportionality_evidence", proportionality_ref))
    changes = record.get("budget_change_records")
    if isinstance(changes, Sequence) and not isinstance(changes, (str, bytes)):
        for index, change in enumerate(changes):
            ref = (
                _text(change.get("evidence_ref") or change.get("cas_ref"))
                if isinstance(change, Mapping)
                else None
            )
            if ref is not None:
                bindings.append((f"budget_change:{index}", ref))
    return tuple(bindings)


def _run_cost_manifest_bindings(
    record: Mapping[str, Any],
    manifest: artifacts.ArtifactManifest,
) -> tuple[tuple[str, str, str], ...]:
    expected = _run_cost_source_bindings(record)
    inputs = {
        item.role.removeprefix("run_cost:"): item
        for item in manifest.inputs
        if item.role.startswith("run_cost:")
    }
    if len(inputs) != len(manifest.inputs) or set(inputs) != {role for role, _ref in expected}:
        raise RunCostProportionalityError(
            "policy_design_run_cost_artifact_lineage_mismatch",
            "Persisted cost ledger source roles do not match its fields.",
            "inputs",
        )
    result: list[tuple[str, str, str]] = []
    for role, evidence_ref in expected:
        input_ref = inputs[role]
        source_id = _content_addressed_artifact_id(evidence_ref)
        if str(input_ref.artifact_id) != source_id or input_ref.manifest_profile_sha256 is None:
            raise RunCostProportionalityError(
                "policy_design_run_cost_artifact_lineage_mismatch",
                f"Persisted cost ledger input for {role!r} does not match its evidence ref.",
                f"inputs.{role}",
            )
        result.append((role, evidence_ref, input_ref.manifest_profile_sha256))
    return tuple(result)


def _content_addressed_artifact_id(value: str) -> str:
    if value.startswith("sha256:"):
        digest = value.removeprefix("sha256:")
    elif value.startswith("cas://sha256/"):
        digest = value.removeprefix("cas://sha256/")
    else:
        digest = ""
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise RunCostProportionalityError(
            "policy_design_run_cost_source_ref_not_content_addressed",
            "Persisted run-cost source refs must resolve to exact CAS artifact IDs.",
            "evidence_ref",
        )
    return f"sha256:{digest}"


def _runtime_event_ref(value: object) -> bool:
    text = _text(value)
    if text is None:
        return False
    return _runtime_artifact_ref(text) or text.startswith("event://")


__all__ = [
    "HIGH_COST_LOW_IMPACT_COST_USD",
    "HIGH_COST_LOW_IMPACT_ELAPSED_SECONDS",
    "HIGH_COST_LOW_IMPACT_REVIEW_HOURS",
    "RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND",
    "RUN_COST_PROPORTIONALITY_LEDGER_CONTRACT_ID",
    "RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION",
    "RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION",
    "RunCostProportionalityError",
    "build_run_cost_proportionality_ledger_from_quality_context",
    "load_run_cost_proportionality_ledger",
    "persist_run_cost_proportionality_ledger",
    "persist_run_cost_proportionality_ledger_from_quality_context",
    "run_cost_ledger_record_id",
    "validate_run_cost_proportionality_blocker",
    "validate_run_cost_proportionality_ledger",
]
