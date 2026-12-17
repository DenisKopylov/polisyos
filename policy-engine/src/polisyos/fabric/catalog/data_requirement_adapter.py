"""Bind Fabric SourceContract candidates against compiled data requirements."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, get_args

from polisyos.core.contracts import DataNeed
from polisyos.data_requirement import (
    CandidateScopeOccurrence,
    CapabilityRequirementResolution,
    DataRequirementScope,
    DataRequirementSpec,
    verify_candidate_scope_occurrence_profile,
)

if TYPE_CHECKING:
    from polisyos.core.contracts import FetchPlan

FABRIC_DATA_REQUIREMENT_BINDINGS_SCHEMA_VERSION = "policyos.fabric.data_requirement_bindings.v1"
CATALOG_DATA_NEED_PROJECTION_SCHEMA_VERSION = "policyos.fabric.catalog_data_need_projection.v1"
_CATALOG_SOURCE_CANDIDATE_PROJECTION_VERSION = "policyos.fabric.catalog_data_need_projection.v2"

_CATALOG_REQUEST_ENVELOPE_FIELDS = frozenset(
    {
        "runtime_grounding_context",
        "capability_requirement_resolutions",
        "catalog_request_context",
    }
)
_DEFAULT_SCOPE_GEOGRAPHIES = frozenset({"geography", "scenario_geography", "state_or_region"})
SOURCE_CONTRACT_PURPOSE_METADATA_KEY = "source_contract_purpose"
SOURCE_CONTRACT_DECISION_TIME_METADATA_KEY = "source_contract_decision_time"


def project_data_requirement_to_catalog_needs(
    *,
    compiled_requirement_spec: object,
) -> tuple[tuple[DataNeed, ...], dict[str, Any]]:
    """Project known requirement scope into Catalog queries without granting admission.

    The return value is either a typed, candidate-only set of ``DataNeed`` rows
    plus a complete limitation report, or a typed refusal with no query rows.
    A Catalog candidate or fetch plan is never an acquired or admitted artifact.
    """

    payload = _payload(compiled_requirement_spec)
    if not payload:
        return (), _catalog_projection_refusal("compiled_requirement_missing")
    allowed = set(DataRequirementSpec.model_fields) | _CATALOG_REQUEST_ENVELOPE_FIELDS
    extra_fields = sorted(set(payload) - allowed)
    if extra_fields:
        return (), _catalog_projection_refusal(
            "compiled_requirement_fields_unrecognized",
            fields=extra_fields,
        )
    typed_payload = {
        field: payload[field] for field in DataRequirementSpec.model_fields if field in payload
    }
    try:
        requirement = DataRequirementSpec.model_validate(typed_payload)
    except (TypeError, ValueError) as exc:
        return (), _catalog_projection_refusal(
            "compiled_requirement_invalid",
            validation_error=type(exc).__name__,
        )

    profile = requirement.metadata.get("scope_profile")
    if not isinstance(profile, Mapping):
        return (), _catalog_projection_refusal(
            "scope_profile_not_established",
            requirement_id=requirement.requirement_id,
            source_scope={
                **requirement.scope.model_dump(mode="json"),
                "quality_minima": requirement.quality_minima.model_dump(mode="json"),
                "required_data_families": list(requirement.required_data_families),
                "recency_horizon": requirement.recency_horizon,
            },
        )
    profile_fields = {
        "profile_id",
        "jurisdiction",
        "time_window",
        "required_constructs",
        "candidate_construct_proposals",
        "time_role",
        "granularity",
        "unrepresented_fields",
        "population",
        "entity_scope",
        "candidate_occurrence",
    }
    unknown_profile_fields = sorted(set(profile) - profile_fields)
    raw_unrepresented_fields = profile.get("unrepresented_fields", ())
    if (
        not isinstance(raw_unrepresented_fields, Sequence)
        or isinstance(
            raw_unrepresented_fields,
            str | bytes | bytearray,
        )
        or any(not isinstance(item, str) or not item.strip() for item in raw_unrepresented_fields)
    ):
        return (), _catalog_projection_refusal(
            "scope_profile_unrepresented_fields_invalid",
            requirement_id=requirement.requirement_id,
        )
    unrepresented_profile_fields = list(raw_unrepresented_fields)
    if unknown_profile_fields or unrepresented_profile_fields:
        return (), _catalog_projection_refusal(
            "scope_profile_fields_unrepresented",
            fields=sorted(set(unknown_profile_fields) | set(unrepresented_profile_fields)),
            requirement_id=requirement.requirement_id,
        )
    profile_id = _catalog_text(profile.get("profile_id"))
    if not profile_id:
        return (), _catalog_projection_refusal(
            "scope_profile_identity_missing",
            requirement_id=requirement.requirement_id,
        )

    candidate_occurrence: CandidateScopeOccurrence | None = None
    raw_candidate_occurrence = profile.get("candidate_occurrence")
    candidate_requirement = _candidate_occurrence_requirement_identity(requirement.requirement_id)
    if raw_candidate_occurrence is not None:
        if candidate_requirement is None:
            return (), _catalog_projection_refusal(
                "candidate_scope_occurrence_requirement_binding_missing",
                requirement_id=requirement.requirement_id,
            )
        try:
            candidate_occurrence = verify_candidate_scope_occurrence_profile(profile)
        except (TypeError, ValueError) as exc:
            return (), _catalog_projection_refusal(
                "candidate_scope_occurrence_invalid",
                detail=str(exc),
                requirement_id=requirement.requirement_id,
            )
        if (
            candidate_occurrence is None
            or (
                candidate_occurrence.need_id,
                candidate_occurrence.scope_content_sha256,
            )
            != candidate_requirement
        ):
            return (), _catalog_projection_refusal(
                "candidate_scope_occurrence_requirement_mismatch",
                requirement_id=requirement.requirement_id,
            )
    elif candidate_requirement is not None:
        return (), _catalog_projection_refusal(
            "candidate_scope_occurrence_missing",
            requirement_id=requirement.requirement_id,
        )

    raw_window = profile.get("time_window")
    if not isinstance(raw_window, Mapping):
        return (), _catalog_projection_refusal(
            "scope_profile_time_window_invalid",
            profile_id=profile_id,
        )
    unknown_window_fields = sorted(set(raw_window) - {"start", "end"})
    if unknown_window_fields:
        return (), _catalog_projection_refusal(
            "scope_profile_time_window_fields_unrepresented",
            fields=unknown_window_fields,
            profile_id=profile_id,
        )
    for field in ("start", "end"):
        value = raw_window.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            return (), _catalog_projection_refusal(
                "scope_profile_time_window_value_invalid",
                field=field,
                profile_id=profile_id,
            )
    for field in ("time_role", "granularity", "population", "entity_scope"):
        value = profile.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            return (), _catalog_projection_refusal(
                "scope_profile_value_invalid",
                field=field,
                profile_id=profile_id,
            )
    if profile.get("population") is not None and (
        profile["population"] != requirement.scope.population
    ):
        return (), _catalog_projection_refusal(
            "scope_profile_population_conflict", profile_id=profile_id
        )
    for field in ("required_constructs", "candidate_construct_proposals"):
        value = profile.get(field, ())
        if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
            return (), _catalog_projection_refusal(
                "scope_profile_constructs_invalid",
                field=field,
                profile_id=profile_id,
            )
        if any(not isinstance(item, str) or not item.strip() for item in value):
            return (), _catalog_projection_refusal(
                "scope_profile_constructs_invalid",
                field=field,
                profile_id=profile_id,
            )
    time_start = _catalog_text(raw_window.get("start")) or None
    time_end = _catalog_text(raw_window.get("end")) or None
    time_role = _catalog_text(profile.get("time_role")) or None
    granularity = _catalog_text(profile.get("granularity")) or None
    supported_time_roles = get_args(DataRequirementScope.model_fields["time_role"].annotation)
    if time_role is not None and time_role not in supported_time_roles:
        return (), _catalog_projection_refusal(
            "scope_profile_time_role_invalid",
            profile_id=profile_id,
        )
    if time_role is not None and time_role != requirement.scope.time_role:
        return (), _catalog_projection_refusal(
            "catalog_time_role_conflict",
            profile_id=profile_id,
            time_role=time_role,
            requirement_time_role=requirement.scope.time_role,
        )
    if (time_start or time_end) and time_role is None:
        return (), _catalog_projection_refusal(
            "catalog_time_role_not_established",
            profile_id=profile_id,
            time_window={"start": time_start, "end": time_end},
        )
    effective_time_role = time_role or requirement.scope.time_role
    if effective_time_role != "observation_time" or (
        (time_start or time_end) and time_role != "observation_time"
    ):
        return (), _catalog_projection_refusal(
            "catalog_time_role_unrepresentable",
            profile_id=profile_id,
            time_role=effective_time_role,
        )
    if not granularity:
        return (), _catalog_projection_refusal(
            "catalog_granularity_not_established",
            profile_id=profile_id,
        )

    raw_profile_geography = profile.get("jurisdiction")
    if raw_profile_geography is not None and (
        not isinstance(raw_profile_geography, str) or not raw_profile_geography.strip()
    ):
        return (), _catalog_projection_refusal(
            "scope_profile_geography_invalid",
            profile_id=profile_id,
        )
    profile_geography = _catalog_text(raw_profile_geography)
    spec_geography = requirement.scope.jurisdiction or requirement.scope.geography
    profile_geography_is_generic = profile_geography.casefold() in _DEFAULT_SCOPE_GEOGRAPHIES
    if (
        profile_geography
        and not profile_geography_is_generic
        and requirement.scope.jurisdiction
        and profile_geography != requirement.scope.jurisdiction
    ):
        return (), _catalog_projection_refusal(
            "scope_profile_geography_conflict",
            profile_id=profile_id,
        )
    declared_geography = (
        profile_geography
        if profile_geography and not profile_geography_is_generic
        else spec_geography
    )
    geography = (
        declared_geography
        if declared_geography.casefold() not in _DEFAULT_SCOPE_GEOGRAPHIES
        else None
    )

    resolution_rows, resolution_error = _catalog_projection_resolutions(payload)
    if resolution_error is not None:
        return (), _catalog_projection_refusal(
            "capability_resolution_invalid",
            detail=resolution_error,
            profile_id=profile_id,
        )
    matching_resolutions = tuple(
        resolution
        for resolution in resolution_rows
        if resolution.query.source_family_alias
        and resolution.query.source_family_alias.casefold()
        in {family.casefold() for family in requirement.required_data_families}
    )
    required_constructs = set(profile.get("required_constructs", ()))
    unbound_resolution_scope = False
    for resolution in matching_resolutions:
        if resolution.query.construct not in required_constructs:
            return (), _catalog_projection_refusal(
                "capability_resolution_construct_mismatch",
                profile_id=profile_id,
                resolution_requirement_id=resolution.query.requirement_id,
                resolution_construct=resolution.query.construct,
            )
        if resolution.scope_profile_id and resolution.scope_profile_id != profile_id:
            return (), _catalog_projection_refusal(
                "capability_resolution_profile_mismatch",
                profile_id=profile_id,
                resolution_profile_id=resolution.scope_profile_id,
            )
        if not resolution.scope_profile_id:
            unbound_resolution_scope = True
        resolution_geography = resolution.query.geography
        resolution_geography_is_generic = (
            resolution_geography.casefold() in _DEFAULT_SCOPE_GEOGRAPHIES
        )
        if geography is None and not resolution_geography_is_generic:
            return (), _catalog_projection_refusal(
                "capability_resolution_geography_not_bound_to_requirement",
                profile_id=profile_id,
                resolution_requirement_id=resolution.query.requirement_id,
            )
        if geography is not None and resolution_geography != geography:
            return (), _catalog_projection_refusal(
                "capability_resolution_geography_mismatch",
                profile_id=profile_id,
            )
        if (
            resolution.query.time_window.start != time_start
            or resolution.query.time_window.end != time_end
        ):
            return (), _catalog_projection_refusal(
                "capability_resolution_time_window_mismatch",
                profile_id=profile_id,
            )
        if profile.get("population") is not None and (
            profile["population"] != requirement.scope.population
            or resolution.query.population_filter.get("type") != profile["population"]
        ):
            return (), _catalog_projection_refusal(
                "capability_resolution_population_mismatch", profile_id=profile_id
            )
        if profile.get("entity_scope") is not None and (
            resolution.query.entity_scope != profile["entity_scope"]
        ):
            return (), _catalog_projection_refusal(
                "capability_resolution_entity_scope_mismatch", profile_id=profile_id
            )

    try:
        candidate_metrics, candidate_sources, discovery_limitations, discovery_present = (
            _catalog_source_candidate_projection(matching_resolutions)
        )
    except ValueError:
        return (), _catalog_projection_refusal(
            "candidate_source_fetch_binding_invalid", profile_id=profile_id
        )

    request_context = payload.get("catalog_request_context")
    if request_context is not None and not isinstance(request_context, Mapping):
        return (), _catalog_projection_refusal(
            "catalog_request_context_invalid",
            profile_id=profile_id,
        )
    context = request_context if isinstance(request_context, Mapping) else {}
    if set(context) - {"budget_fields", "availability_fields"}:
        return (), _catalog_projection_refusal(
            "catalog_request_context_fields_unrecognized",
            profile_id=profile_id,
        )
    budget_fields = context.get("budget_fields", {})
    availability_fields = context.get("availability_fields", {})
    if not isinstance(budget_fields, Mapping) or not isinstance(availability_fields, Mapping):
        return (), _catalog_projection_refusal(
            "catalog_request_context_fields_invalid",
            profile_id=profile_id,
        )
    if budget_fields:
        zero_budget = any(
            type(value) in {int, float} and float(value) == 0.0 for value in budget_fields.values()
        )
        return (), _catalog_projection_refusal(
            "catalog_zero_budget_unrepresentable"
            if zero_budget
            else "catalog_budget_unrepresentable",
            budget_fields=sorted(str(key) for key in budget_fields),
            profile_id=profile_id,
        )
    if availability_fields:
        return (), _catalog_projection_refusal(
            "catalog_availability_filter_unrepresentable",
            availability_fields=sorted(str(key) for key in availability_fields),
            profile_id=profile_id,
        )

    requested_metrics = tuple(
        dict.fromkeys(
            metric
            for family in requirement.required_data_families
            for metric in candidate_metrics.get(family.casefold(), (family,))
        )
    )
    needs = tuple(
        DataNeed(
            metric=metric,
            geography=geography,
            time_start=time_start,
            time_end=time_end,
            granularity=granularity,
            quality_min=requirement.quality_minima.min_quality_score,
            purpose="n7_catalog_candidate_resolution",
        )
        for metric in requested_metrics
    )
    mapped_paths = {
        "required_data_families",
        "scope.geography",
        "scope.jurisdiction",
        "scope.time_role",
        "quality_minima.min_quality_score",
        "metadata.scope_profile.profile_id",
        "metadata.scope_profile.jurisdiction",
        "metadata.scope_profile.time_window.start",
        "metadata.scope_profile.time_window.end",
        "metadata.scope_profile.time_role",
        "metadata.scope_profile.granularity",
        "metadata.scope_profile.required_constructs",
        "metadata.scope_profile.candidate_construct_proposals",
        "metadata.scope_profile.population",
        "metadata.scope_profile.entity_scope",
    }
    if candidate_occurrence is not None:
        mapped_paths.update(
            {
                "metadata.scope_profile.candidate_occurrence.need_id",
                "metadata.scope_profile.candidate_occurrence.schema_version",
                "metadata.scope_profile.candidate_occurrence.scope_content_sha256",
                "metadata.scope_profile.candidate_occurrence.measurement_unit",
                "metadata.scope_profile.candidate_occurrence.period_basis",
            }
        )
    unrepresented = sorted(
        path
        for path, value in _catalog_requirement_leaf_paths(requirement.model_dump(mode="json"))
        if path not in mapped_paths and value not in (None, "", [], {})
    )
    limitations = ["catalog_resolution_is_candidate_only"]
    if not matching_resolutions:
        limitations.append("capability_resolution_not_established_for_source_family")
    elif unbound_resolution_scope or any(
        resolution.state == "not_established" for resolution in matching_resolutions
    ):
        limitations.append("capability_resolution_not_established")
    if not time_role:
        limitations.append("time_role_not_established")
    if not geography:
        limitations.append("geography_not_established")
    candidate_scope: dict[str, str | None] | None = None
    if candidate_occurrence is not None:
        candidate_scope = {
            "schema_version": candidate_occurrence.schema_version,
            "need_id": candidate_occurrence.need_id,
            "scope_content_sha256": candidate_occurrence.scope_content_sha256,
            "measurement_unit": candidate_occurrence.measurement_unit,
            "period_basis": candidate_occurrence.period_basis,
        }
        if candidate_occurrence.measurement_unit is not None:
            limitations.append("candidate_measurement_unit_not_enforced_by_catalog_query")
        if candidate_occurrence.period_basis is not None:
            limitations.append("candidate_period_basis_not_enforced_by_catalog_query")
    if unrepresented:
        limitations.append("compiled_requirement_fields_not_enforced_by_catalog_query")
    limitations.extend(discovery_limitations)
    report = {
        "schema_version": (
            _CATALOG_SOURCE_CANDIDATE_PROJECTION_VERSION
            if discovery_present
            else CATALOG_DATA_NEED_PROJECTION_SCHEMA_VERSION
        ),
        "disposition": "candidate_only",
        "authority_status": "not_established",
        "requirement_id": requirement.requirement_id,
        "scope_profile_id": profile_id,
        "source_scope": {
            "geography": declared_geography,
            "catalog_geography": geography,
            "population": requirement.scope.population,
            "time": requirement.scope.time,
            "time_role": time_role,
            "time_window": {"start": time_start, "end": time_end},
            "granularity": granularity,
            "recency_horizon": requirement.recency_horizon,
            "quality_minima": requirement.quality_minima.model_dump(mode="json"),
        },
        "mapped_data_needs": [need.model_dump(mode="json") for need in needs],
        "capability_resolution_status": (
            "not_established"
            if not matching_resolutions
            or unbound_resolution_scope
            or any(resolution.state == "not_established" for resolution in matching_resolutions)
            else "binding_returned_candidate_only"
        ),
        "resolution_requirement_ids": [
            resolution.query.requirement_id for resolution in matching_resolutions
        ],
        "unrepresented_requirement_fields": unrepresented,
        "budget_status": "not_established_at_catalog_boundary",
        "availability_status": "not_established_at_catalog_boundary",
        "limitations": limitations,
    }
    if profile.get("entity_scope") is not None:
        report["source_scope"]["entity_scope"] = profile["entity_scope"]
    if candidate_scope is not None:
        report["source_scope"]["candidate_occurrence"] = candidate_scope
    if discovery_present:
        report["candidate_source_constraints"] = candidate_sources
        report["candidate_discovery_satisfies_claim_evidence"] = False
        report["candidate_discovery_requires_native_source_admission"] = True
    return needs, report


def _catalog_source_candidate_projection(
    resolutions: Sequence[CapabilityRequirementResolution],
) -> tuple[dict[str, tuple[str, ...]], list[dict[str, Any]], list[str], bool]:
    """Project exact governed descriptors, without borrowing their claim authority."""

    metrics: dict[str, list[str]] = {}
    sources: list[dict[str, Any]] = []
    limitations: list[str] = []
    present = False
    for resolution in resolutions:
        discovery = resolution.candidate_discovery
        if discovery is None:
            continue
        present = True
        limitations.extend(discovery.limitations)
        if discovery.state == "no_match":
            limitations.append("candidate_source_discovery_no_match")
        for candidate in discovery.candidates:
            family = resolution.query.source_family_alias
            if family is None:
                continue
            for asset in candidate.source_assets:
                metadata = asset.get("metadata", {})
                metadata = metadata if isinstance(metadata, Mapping) else {}
                binding = metadata.get("catalog_fetch_binding")
                if binding is not None and (
                    not isinstance(binding, Mapping)
                    or set(binding) != {"metric_id", "connector_id", "dataset_id", "profile_id"}
                    or any(
                        not isinstance(binding[field], str) or not binding[field].strip()
                        for field in ("metric_id", "connector_id", "dataset_id")
                    )
                    or (
                        binding["profile_id"] is not None
                        and (
                            not isinstance(binding["profile_id"], str)
                            or not binding["profile_id"].strip()
                        )
                    )
                ):
                    raise ValueError("candidate_source_fetch_binding_invalid")
                metric = binding["metric_id"] if binding is not None else resolution.query.construct
                if binding is not None:
                    metrics.setdefault(family.casefold(), []).append(metric)
                else:
                    # Inventory is not an executable source selection. Preserve
                    # legacy family search until an actual binding is declared.
                    limitations.append("candidate_catalog_fetch_binding_not_established")
                sources.append(
                    {
                        "requirement_id": resolution.query.requirement_id,
                        "query": resolution.query.model_dump(mode="json", by_alias=True),
                        "capability_index_ref": discovery.capability_index_ref,
                        "rule_version_ref": discovery.rule_version_ref,
                        "capability_ref": candidate.capability_ref,
                        "construct_ref": candidate.construct_ref,
                        "required_construct": resolution.query.construct,
                        "content_digest": candidate.content_digest,
                        "source_asset_ref": asset["ref"],
                        "source_family_alias": family,
                        "metric_id": metric,
                        "catalog_fetch_binding": dict(binding)
                        if isinstance(binding, Mapping)
                        else None,
                        "catalog_fetch_binding_status": "declared_candidate"
                        if binding is not None
                        else "not_established",
                        "declared_scope": dict(candidate.scope),
                        "source_semantics": dict(metadata),
                        "limitations": list(candidate.limitations),
                        "satisfies_claim_evidence": False,
                        "requires_native_source_admission": True,
                    }
                )
    return (
        {family: tuple(dict.fromkeys(values)) for family, values in metrics.items()},
        sources,
        list(dict.fromkeys(limitations)),
        present,
    )


def validate_catalog_candidate_fetch_plans(
    *,
    requirement_projection: Mapping[str, Any],
    fetch_plans: Sequence[FetchPlan],
    allow_fallback: bool = False,
) -> None:
    """Require selected candidate plans to use the declared source before fetching.

    This checks plan identity, not source permission, units, population adequacy,
    currentness, or observation authority. Those remain native admission duties.
    Legacy projections without a candidate-discovery result retain their route.

    Args:
        requirement_projection: Projection recomputed from the compiler result.
        fetch_plans: Actual Catalog plans about to be physically executed.
        allow_fallback: Whether the actual executor may dispatch fallback targets.

    Raises:
        ValueError: A plan or fallback does not match any declared source for its metric.
    """

    raw_constraints = requirement_projection.get("candidate_source_constraints")
    if raw_constraints is None:
        return
    if not isinstance(raw_constraints, list):
        raise ValueError("catalog_candidate_source_constraints_invalid")
    by_metric: dict[str, list[Mapping[str, Any]]] = {}
    for constraint in raw_constraints:
        if not isinstance(constraint, Mapping):
            raise ValueError("catalog_candidate_source_constraint_invalid")
        if (
            constraint.get("catalog_fetch_binding_status") == "not_established"
            and constraint.get("catalog_fetch_binding") is None
        ):
            continue
        metric = _catalog_text(constraint.get("metric_id"))
        if not metric:
            raise ValueError("catalog_candidate_source_metric_missing")
        by_metric.setdefault(metric, []).append(constraint)
    requested_metrics = {
        _catalog_text(need.get("metric"))
        for need in requirement_projection.get("mapped_data_needs", ())
        if isinstance(need, Mapping)
    }

    def validate_target(*, metric: str, connector: str, dataset: str, profile: str | None) -> None:
        if metric not in requested_metrics:
            raise ValueError("catalog_candidate_source_plan_metric_mismatch")
        constraints = by_metric.get(metric)
        if constraints is None:
            return
        actual = {
            "metric_id": metric,
            "connector_id": connector,
            "dataset_id": dataset,
            "profile_id": profile,
        }
        if not any(constraint.get("catalog_fetch_binding") == actual for constraint in constraints):
            raise ValueError("catalog_candidate_source_fetch_binding_mismatch")

    for plan in fetch_plans:
        validate_target(
            metric=plan.metric_id,
            connector=plan.connector_id,
            dataset=plan.dataset_id,
            profile=plan.profile_id,
        )
        for fallback in plan.fallbacks if allow_fallback else ():
            # A fallback belongs to this same requested metric occurrence.
            if fallback.metric_id not in {None, plan.metric_id}:
                if plan.metric_id in by_metric:
                    raise ValueError("catalog_candidate_source_fallback_metric_mismatch")
                continue
            validate_target(
                metric=plan.metric_id,
                connector=fallback.connector_id,
                dataset=fallback.dataset_id,
                profile=fallback.profile_id,
            )


def _catalog_projection_resolutions(
    payload: Mapping[str, Any],
) -> tuple[tuple[CapabilityRequirementResolution, ...], str | None]:
    raw_rows = payload.get("capability_requirement_resolutions", ())
    if raw_rows is None:
        return (), None
    if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, str | bytes | bytearray):
        return (), "resolution_rows_not_a_sequence"
    rows: list[CapabilityRequirementResolution] = []
    for index, raw in enumerate(raw_rows):
        row_payload = _payload(raw)
        if not row_payload:
            return (), f"resolution_row_{index}_not_a_mapping"
        try:
            rows.append(CapabilityRequirementResolution.model_validate(row_payload))
        except (TypeError, ValueError) as exc:
            return (), f"resolution_row_{index}_{type(exc).__name__}"
    return tuple(rows), None


def _catalog_requirement_leaf_paths(
    value: object,
    *,
    prefix: str = "",
) -> tuple[tuple[str, object], ...]:
    """Enumerate actual nested requirement data so new typed fields fail visible."""

    if isinstance(value, Mapping):
        return tuple(
            row
            for key, child in value.items()
            for row in _catalog_requirement_leaf_paths(child, prefix=f"{prefix}.{key}".strip("."))
        )
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        if not value:
            return ((prefix, value),)
        return tuple(
            row
            for index, child in enumerate(value)
            for row in _catalog_requirement_leaf_paths(child, prefix=f"{prefix}[{index}]")
        )
    return ((prefix, value),)


def _catalog_projection_refusal(
    reason_code: str,
    **details: object,
) -> dict[str, Any]:
    return {
        "schema_version": CATALOG_DATA_NEED_PROJECTION_SCHEMA_VERSION,
        "disposition": "refused",
        "authority_status": "not_established",
        "reason_codes": [reason_code],
        "limitations": ["no_catalog_request_emitted"],
        **details,
    }


def _catalog_text(value: object) -> str:
    """Read only actual text values from the open metadata carrier."""

    return value.strip() if isinstance(value, str) else ""


def build_source_contract_requirement_bindings(
    *,
    data_requirement_specs: Sequence[DataRequirementSpec | Mapping[str, Any]],
    source_contract_candidates: Sequence[Mapping[str, Any]],
    selected_candidate_refs: Sequence[str] = (),
    capability_bindings: Sequence[Mapping[str, Any] | object] = (),
) -> dict[str, Any]:
    """Classify SourceContract candidates against compiled DataRequirementSpec rows.

    Args:
        data_requirement_specs: Claim-bound compiled requirements.
        source_contract_candidates: Fabric source candidates with source family,
            present facets, and optional source contract validation status.
        selected_candidate_refs: Candidate refs that an upstream selector already
            attempted to use. Nonmatching selected refs are rejected; other
            nonmatching refs remain context-only inventory.
        capability_bindings: Shared capability-graph binding results from the
            requirement-to-capability resolver. A capability alone cannot prove
            that a source contract governs the selected assets. Retain the
            proposal and its limits without falling back to source-family guesses.

    Returns:
        A JSON-serializable selected/rejected/blocked/context_only binding report.
    """

    specs = tuple(_coerce_spec(item) for item in data_requirement_specs)
    candidates = tuple(_candidate(item) for item in source_contract_candidates)
    selected_refs = {_text(item) for item in selected_candidate_refs if _text(item)}
    capability_rows = _capability_requirement_bindings(
        specs=specs,
        capability_bindings=capability_bindings,
    )
    capability_answered_requirements = {
        _text(row.get("requirement_id"))
        for row in capability_rows
        if row.get("binding_status") in {"selected", "blocked"} and _text(row.get("requirement_id"))
    }
    required_families = {
        family.casefold() for spec in specs for family in spec.required_data_families if family
    }
    matched_candidate_refs: set[str] = set()
    bindings: list[dict[str, Any]] = []

    for spec in specs:
        if spec.requirement_id in capability_answered_requirements:
            continue
        for source_family in spec.required_data_families:
            matching = [
                candidate
                for candidate in candidates
                if candidate["source_family"].casefold() == source_family.casefold()
            ]
            if not matching:
                bindings.append(_blocked_requirement_binding(spec, source_family, candidates))
                continue
            candidate = _best_candidate(matching, spec.mandatory_facets)
            matched_candidate_refs.add(candidate["candidate_ref"])
            bindings.append(_candidate_requirement_binding(spec, source_family, candidate))

    for candidate in candidates:
        candidate_ref = candidate["candidate_ref"]
        if candidate_ref in matched_candidate_refs:
            continue
        if candidate["source_family"].casefold() in required_families:
            continue
        binding_status = "rejected" if candidate_ref in selected_refs else "context_only"
        bindings.append(
            {
                "data_requirement_id": None,
                "requirement_id": None,
                "claim_id": None,
                "source_family": candidate["source_family"],
                "candidate_ref": candidate_ref,
                "binding_status": binding_status,
                "reason_code": "no_matching_data_requirement_spec"
                if binding_status == "rejected"
                else "outside_compiled_data_requirement",
                "authority_surface": "context_inventory",
                "present_facets": sorted(candidate["present_facets"]),
                "missing_facets": [],
                "source_contract_validation": dict(candidate["source_contract_validation"]),
            }
        )

    summary = {
        "requirements": sum(len(spec.required_data_families) for spec in specs),
        "selected": _count((*capability_rows, *bindings), "selected"),
        "rejected": _count((*capability_rows, *bindings), "rejected"),
        "blocked": _count((*capability_rows, *bindings), "blocked"),
        "context_only": _count((*capability_rows, *bindings), "context_only"),
    }
    if capability_rows:
        summary["capability_binding_count"] = len(capability_rows)
    return {
        "schema_version": FABRIC_DATA_REQUIREMENT_BINDINGS_SCHEMA_VERSION,
        "requirement_source": "compiled_data_requirement_spec",
        "summary": summary,
        "source_contract_bindings": [*capability_rows, *bindings],
    }


def validate_source_contract_scope_applicability(
    validation: Mapping[str, Any],
    *,
    purpose: object,
    decision_time: object,
    verified_source_contract: object | None = None,
) -> dict[str, Any]:
    """Compare explicit use and aware decision time with verified SourceContract terms.

    This check does not translate between claim-use vocabularies or grant a
    source-use authorization. It recomputes the content hash from the internal
    typed contract handoff before evaluating one exact use and decision time.
    """

    source_hash = _text(validation.get("content_hash"))
    computed_hash = _text(validation.get("computed_content_hash"))
    evidence = validation.get("source_contract_evidence")
    if (
        _text(validation.get("status")).casefold() != "pass"
        or _text(validation.get("source_contract_status")).casefold() != "active"
        or _text(validation.get("content_hash_status")).casefold() != "verified"
        or not source_hash.startswith("sha256:")
        or source_hash != computed_hash
        or not isinstance(evidence, Sequence)
        or isinstance(evidence, str | bytes | bytearray)
        or len(evidence) != 1
        or not isinstance(evidence[0], Mapping)
    ):
        return {
            "status": "blocked",
            "reason_code": "source_contract_validation_not_verified",
            "reason_codes": ["source_contract_validation_not_verified"],
            "purpose_status": "not_established",
            "term_status": "not_established",
        }

    row = evidence[0]
    row_id = _text(row.get("source_contract_id"))
    source_contract_id = _text(
        validation.get("source_contract_id") or validation.get("source_contract_ref")
    )
    row_version = _text(row.get("version"))
    row_status = _text(row.get("status")).casefold()
    provenance = row.get("provenance")
    issues = row.get("issues")
    if (
        not source_contract_id
        or row_id != source_contract_id
        or row_version != _text(validation.get("source_contract_version"))
        or row_status != "active"
        or _text(row.get("content_hash_status")).casefold() != "verified"
        or _text(row.get("content_hash")) != source_hash
        or _text(row.get("computed_content_hash")) != computed_hash
        or _text(row.get("schema_status")).casefold() != "valid"
        or not isinstance(provenance, Sequence)
        or isinstance(provenance, str | bytes | bytearray)
        or not provenance
        or (
            isinstance(issues, Sequence)
            and not isinstance(issues, str | bytes | bytearray)
            and issues
        )
    ):
        return {
            "status": "blocked",
            "reason_code": "source_contract_validation_not_verified",
            "reason_codes": ["source_contract_validation_not_verified"],
            "purpose_status": "not_established",
            "term_status": "not_established",
        }

    try:
        from polisyos.fabric import SourceContract

        if not isinstance(verified_source_contract, SourceContract):
            raise TypeError("a typed SourceContract handoff is required")
        contract = verified_source_contract
        contract_hash = contract.content_hash
    except (ImportError, AttributeError, TypeError, ValueError, RecursionError):
        return {
            "status": "blocked",
            "reason_code": "source_contract_validation_not_verified",
            "reason_codes": ["source_contract_validation_not_verified"],
            "purpose_status": "not_established",
            "term_status": "not_established",
        }

    if (
        contract.id != row_id
        or contract.version != row_version
        or _text(contract.status).casefold() != "active"
        or contract_hash != source_hash
        or contract_hash != computed_hash
    ):
        return {
            "status": "blocked",
            "reason_code": "source_contract_validation_not_verified",
            "reason_codes": ["source_contract_validation_not_verified"],
            "purpose_status": "not_established",
            "term_status": "not_established",
        }

    typed_terms = contract.terms
    allowed_uses = _source_contract_use_values(typed_terms.allowed_uses)
    disallowed_uses = _source_contract_use_values(typed_terms.disallowed_uses)
    typed_deprecation = contract.deprecation
    expected_terms = {
        "allowed_uses": list(allowed_uses) if allowed_uses is not None else None,
        "disallowed_uses": list(disallowed_uses) if disallowed_uses is not None else None,
        "terms_url": _text(typed_terms.terms_url) or None,
        "attribution_required": typed_terms.attribution_required,
    }
    expected_deprecation = {
        "deprecated_at": _source_contract_datetime_text(
            typed_deprecation.deprecated_at if typed_deprecation is not None else None
        ),
        "sunset_at": _source_contract_datetime_text(
            typed_deprecation.sunset_at if typed_deprecation is not None else None
        ),
        "replacement_contract_id": (
            _text(typed_deprecation.replacement_contract_id) or None
            if typed_deprecation is not None
            else None
        ),
    }
    if row.get("terms") != expected_terms or row.get("deprecation") != expected_deprecation:
        return {
            "status": "blocked",
            "reason_code": "source_contract_validation_not_verified",
            "reason_codes": ["source_contract_validation_not_verified"],
            "purpose_status": "not_established",
            "term_status": "not_established",
            "source_contract_id": row_id,
            "source_contract_version": row_version,
            "content_hash": source_hash,
        }
    terms = expected_terms
    deprecation = expected_deprecation
    allowed_uses = _source_contract_use_values(terms.get("allowed_uses"))
    disallowed_uses = _source_contract_use_values(terms.get("disallowed_uses"))
    purpose_text = purpose.strip() if isinstance(purpose, str) and purpose.strip() else None
    purpose_status = "not_established"
    purpose_reasons: list[str] = []
    if purpose is None or (isinstance(purpose, str) and not purpose.strip()):
        purpose_reasons.append("source_contract_purpose_missing")
    elif not isinstance(purpose, str):
        purpose_reasons.append("source_contract_purpose_invalid")
    elif allowed_uses is None or disallowed_uses is None:
        purpose_reasons.append("source_contract_terms_missing")
    elif purpose_text in disallowed_uses:
        purpose_status = "blocked"
        purpose_reasons.append("source_contract_purpose_disallowed")
    elif purpose_text not in allowed_uses:
        purpose_status = "blocked"
        purpose_reasons.append("source_contract_purpose_not_allowed")
    else:
        purpose_status = "pass"

    parsed_decision_time, decision_time_error = _source_contract_aware_datetime(decision_time)
    decision_time_text = (
        parsed_decision_time.isoformat().replace("+00:00", "Z")
        if parsed_decision_time is not None
        else None
    )
    deprecated_at, deprecated_error = _optional_source_contract_datetime(
        deprecation.get("deprecated_at")
    )
    sunset_at, sunset_error = _optional_source_contract_datetime(deprecation.get("sunset_at"))
    term_reasons: list[str] = []
    if decision_time_error == "missing":
        term_reasons.append("source_contract_decision_time_missing")
        term_status = "not_established"
    elif decision_time_error == "not_aware":
        term_reasons.append("source_contract_decision_time_not_aware")
        term_status = "blocked"
    elif decision_time_error:
        term_reasons.append("source_contract_decision_time_invalid")
        term_status = "blocked"
    else:
        term_status = "pass"
    if deprecated_error or sunset_error:
        term_reasons.append("source_contract_effective_term_invalid")
        term_status = "blocked"
    elif deprecated_at is not None and sunset_at is not None and deprecated_at >= sunset_at:
        term_reasons.append("source_contract_effective_term_interval_invalid")
        term_status = "blocked"
    elif (
        parsed_decision_time is not None
        and sunset_at is not None
        and parsed_decision_time >= sunset_at
    ):
        term_reasons.append("source_contract_sunset")
        term_status = "blocked"
    elif (
        parsed_decision_time is not None
        and deprecated_at is not None
        and parsed_decision_time >= deprecated_at
    ):
        term_reasons.append("source_contract_deprecation_effective")
        term_status = "blocked"

    reason_codes = [*purpose_reasons, *term_reasons]
    return {
        "status": "pass" if not reason_codes else "blocked",
        "reason_code": reason_codes[0] if reason_codes else None,
        "reason_codes": reason_codes,
        "source_contract_id": row_id,
        "source_contract_version": row_version,
        "content_hash": source_hash,
        "purpose": purpose_text,
        "purpose_status": purpose_status,
        "decision_time": decision_time_text,
        "term_status": term_status,
        "allowed_uses": list(allowed_uses) if allowed_uses is not None else None,
        "disallowed_uses": list(disallowed_uses) if disallowed_uses is not None else None,
        "terms_url": _text(terms.get("terms_url")) or None,
        "attribution_required": (
            terms.get("attribution_required")
            if isinstance(terms.get("attribution_required"), bool)
            else None
        ),
        "deprecated_at": (
            deprecated_at.isoformat().replace("+00:00", "Z") if deprecated_at is not None else None
        ),
        "sunset_at": sunset_at.isoformat().replace("+00:00", "Z")
        if sunset_at is not None
        else None,
    }


def _source_contract_datetime_text(value: object) -> str | None:
    parsed, error = _source_contract_aware_datetime(value)
    if error or parsed is None:
        return None
    return parsed.isoformat().replace("+00:00", "Z")


def _source_contract_use_values(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
        return None
    if any(not isinstance(item, str) or not item.strip() for item in value):
        return None
    return tuple(sorted({item.strip() for item in value}))


def _source_contract_aware_datetime(value: object) -> tuple[datetime | None, str | None]:
    if value is None or value == "":
        return None, "missing"
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None, "missing"
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None, "invalid"
    else:
        return None, "invalid"
    try:
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None, "not_aware"
        return parsed.astimezone(UTC), None
    except (OverflowError, ValueError):
        return None, "invalid"


def _optional_source_contract_datetime(
    value: object,
) -> tuple[datetime | None, str | None]:
    if value is None or value == "":
        return None, None
    return _source_contract_aware_datetime(value)


def _candidate_requirement_binding(
    spec: DataRequirementSpec,
    source_family: str,
    candidate: Mapping[str, Any],
) -> dict[str, Any]:
    present_facets = set(candidate["present_facets"])
    missing_facets = sorted(facet for facet in spec.mandatory_facets if facet not in present_facets)
    validation = dict(candidate["source_contract_validation"])
    validation_status = _text(validation.get("status")).casefold()
    scope_applicability: Mapping[str, Any] | None = None
    if validation_status == "pass":
        scope_applicability = validate_source_contract_scope_applicability(
            validation,
            purpose=spec.metadata.get(SOURCE_CONTRACT_PURPOSE_METADATA_KEY),
            decision_time=spec.metadata.get(SOURCE_CONTRACT_DECISION_TIME_METADATA_KEY),
            verified_source_contract=candidate.get("_verified_source_contract_model"),
        )
        validation["scope_applicability"] = dict(scope_applicability)
    else:
        validation.pop("scope_applicability", None)
    scope_status = (
        _text(scope_applicability.get("status")).casefold()
        if scope_applicability is not None
        else "not_established"
    )
    if not missing_facets and validation_status == "pass" and scope_status == "pass":
        binding_status = "selected"
        reason_code = None
        authority_surface = "compiled_data_requirement"
    else:
        binding_status = "rejected"
        reason_code = (
            _text(scope_applicability.get("reason_code"))
            if validation_status == "pass" and scope_status != "pass" and scope_applicability
            else _candidate_rejection_reason(missing_facets, validation_status)
        )
        authority_surface = "fabric_source_contract_validation"
    return {
        "data_requirement_id": spec.requirement_id,
        "requirement_id": spec.requirement_id,
        "claim_id": spec.claim_id,
        "source_family": source_family,
        "required_data_families": list(spec.required_data_families),
        "candidate_ref": candidate["candidate_ref"],
        "binding_status": binding_status,
        "reason_code": reason_code,
        "authority_surface": authority_surface,
        "present_facets": sorted(present_facets),
        "missing_facets": missing_facets,
        "mandatory_facets": list(spec.mandatory_facets),
        "admissibility_predicates": list(spec.admissibility_predicates),
        "source_contract_validation": validation,
    }


def _blocked_requirement_binding(
    spec: DataRequirementSpec,
    source_family: str,
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        "data_requirement_id": spec.requirement_id,
        "requirement_id": spec.requirement_id,
        "claim_id": spec.claim_id,
        "source_family": source_family,
        "required_data_families": list(spec.required_data_families),
        "candidate_ref": None,
        "binding_status": "blocked",
        "reason_code": "required_source_family_absent",
        "authority_surface": "compiled_data_requirement",
        "present_facets": [],
        "missing_facets": list(spec.mandatory_facets),
        "mandatory_facets": list(spec.mandatory_facets),
        "admissibility_predicates": list(spec.admissibility_predicates),
        "source_contract_validation": {
            "status": "missing",
            "reason_code": "source_family_absent",
        },
        "rejected_candidate_source_families": sorted(
            {candidate["source_family"] for candidate in candidates if candidate["source_family"]}
        ),
    }


def _capability_requirement_bindings(
    *,
    specs: Sequence[DataRequirementSpec],
    capability_bindings: Sequence[Mapping[str, Any] | object],
) -> list[dict[str, Any]]:
    specs_by_id = {spec.requirement_id: spec for spec in specs}
    rows: list[dict[str, Any]] = []
    for raw in capability_bindings:
        binding = _payload(raw)
        requirement_id = _text(binding.get("requirement_id"))
        spec = specs_by_id.get(requirement_id)
        if spec is None:
            continue
        status = _text(binding.get("status"))
        capability_ref = _text(
            binding.get("selected_capability_ref") or binding.get("capability_ref")
        )
        capability_selected = status.startswith("selected_")
        capability_blocked = status.startswith("blocked_")
        if not (capability_selected or capability_blocked):
            continue
        raw_validation = binding.get("source_contract_validation")
        validation = (
            dict(raw_validation)
            if isinstance(raw_validation, Mapping)
            else {"status": "missing", "reason_code": "source_contract_validation_missing"}
        )
        verified_source_contract = _take_contract_model(binding, validation)
        scope_applicability = validate_source_contract_scope_applicability(
            validation,
            purpose=spec.metadata.get(SOURCE_CONTRACT_PURPOSE_METADATA_KEY),
            decision_time=spec.metadata.get(SOURCE_CONTRACT_DECISION_TIME_METADATA_KEY),
            verified_source_contract=verified_source_contract,
        )
        validation["scope_applicability"] = scope_applicability
        # CapabilityBindingResult selects a capability, not a source contract for
        # its assets. Even a valid contract alongside that result cannot supply
        # the missing owner link. Preserve both observations for acquisition.
        if not capability_selected:
            reason = _text(binding.get("blocked_reasons")) or status
        elif scope_applicability.get("status") != "pass":
            reason = _text(scope_applicability.get("reason_code"))
        elif not capability_ref:
            reason = "capability_binding_reference_missing"
        else:
            reason = "capability_source_contract_link_not_verified"
        source_assets = _mapping_list(binding.get("source_assets"))
        base = {
            "data_requirement_id": spec.requirement_id,
            "requirement_id": spec.requirement_id,
            "claim_id": spec.claim_id,
            "source_family": _source_family_for_binding(spec, binding),
            "required_data_families": list(spec.required_data_families),
            "candidate_ref": capability_ref or None,
            "capability_ref": capability_ref or None,
            "construct_ref": _text(binding.get("construct_ref")) or None,
            "capability_index_ref": _text(binding.get("capability_index_ref")) or None,
            "construct_registry_ref": _text(binding.get("construct_registry_ref")) or None,
            "authority_composition_rule_ref": _text(
                binding.get("authority_composition_rule_ref") or binding.get("rule_version_ref")
            )
            or None,
            "authority_envelope_result": _text(binding.get("authority_envelope_result")) or None,
            "authority_surface": "capability_graph",
            "capability_binding_status": status,
            "source_contract_scope_context": {
                "requirement_id": spec.requirement_id,
                "purpose": spec.metadata.get(SOURCE_CONTRACT_PURPOSE_METADATA_KEY),
                "decision_time": spec.metadata.get(SOURCE_CONTRACT_DECISION_TIME_METADATA_KEY),
            },
            "source_assets": source_assets,
            "source_asset_refs": [
                _text(asset.get("ref")) for asset in source_assets if _text(asset.get("ref"))
            ],
            "field_refs": sorted(
                {field for asset in source_assets for field in _text_list(asset.get("fields"))}
            ),
            "rights_envelope": _payload(binding.get("rights_envelope")),
            "quality_score": _payload(binding.get("quality_score")),
            "limitations": _text_list(binding.get("limitations")),
            "conflict_markers": _mapping_list(binding.get("conflict_markers")),
            "present_facets": [],
            "missing_facets": list(spec.mandatory_facets),
            "mandatory_facets": list(spec.mandatory_facets),
            "admissibility_predicates": list(spec.admissibility_predicates),
            "source_contract_validation": validation,
        }
        rows.append(
            {
                **base,
                "binding_status": "blocked",
                "source_contract_link_status": "verification_missing",
                "reason_code": reason,
            }
        )
        for rejected in _mapping_list(binding.get("rejected_alternatives")):
            rejected_ref = _text(
                rejected.get("capability_ref")
                or rejected.get("selected_capability_ref")
                or rejected.get("candidate_ref")
            )
            rows.append(
                {
                    "data_requirement_id": spec.requirement_id,
                    "requirement_id": spec.requirement_id,
                    "claim_id": spec.claim_id,
                    "source_family": _text(rejected.get("source_family"))
                    or _source_family_for_binding(spec, binding),
                    "candidate_ref": rejected_ref or None,
                    "capability_ref": rejected_ref or None,
                    "construct_ref": rejected.get("construct_ref") or binding.get("construct_ref"),
                    "capability_index_ref": binding.get("capability_index_ref"),
                    "construct_registry_ref": binding.get("construct_registry_ref"),
                    "authority_composition_rule_ref": binding.get("authority_composition_rule_ref")
                    or binding.get("rule_version_ref"),
                    "binding_status": "rejected",
                    "reason_code": _text(rejected.get("rejection_reason"))
                    or "capability_rejected_alternative",
                    "rejection_severity": _text(rejected.get("rejection_severity")) or "soft",
                    "authority_surface": "capability_graph",
                    "present_facets": [],
                    "missing_facets": [],
                    "source_contract_validation": {
                        "status": "rejected",
                        "reason_code": _text(rejected.get("rejection_reason"))
                        or "capability_rejected_alternative",
                    },
                }
            )
    return rows


def _candidate_rejection_reason(
    missing_facets: Sequence[str],
    validation_status: str,
) -> str:
    if validation_status == "missing":
        return "source_contract_missing"
    if validation_status in {"blocked", "inactive", "sunset"}:
        return "source_contract_not_active"
    if validation_status and validation_status != "pass":
        return "source_contract_validation_failed"
    if missing_facets:
        return "source_contract_facets_missing"
    return "source_contract_validation_failed"


def _best_candidate(
    candidates: Sequence[Mapping[str, Any]],
    mandatory_facets: Sequence[str],
) -> Mapping[str, Any]:
    expected = set(mandatory_facets)
    return max(
        candidates,
        key=lambda candidate: len(expected & set(candidate["present_facets"])),
    )


def _take_contract_model(
    candidate: Mapping[str, Any], validation: dict[str, Any] | None
) -> object | None:
    """Consume private typed evidence once and keep it out of the projection."""
    model = candidate.get("_verified_source_contract_model")
    nested = (
        validation.pop("_verified_source_contract_model", None) if validation is not None else None
    )
    if model is not None and nested is not None and nested is not model:
        return None
    return nested if model is None else model


def _candidate(candidate: Mapping[str, Any]) -> dict[str, Any]:
    validation = candidate.get("source_contract_validation")
    validation_payload = dict(validation) if isinstance(validation, Mapping) else None
    verified_source_contract = _take_contract_model(candidate, validation_payload)
    return {
        "candidate_ref": _text(candidate.get("candidate_ref"))
        or f"source-contract-candidate:{_text(candidate.get('source_family')) or 'unknown'}",
        "source_family": _text(candidate.get("source_family")) or "unknown",
        "present_facets": _text_set(candidate.get("present_facets")),
        "source_contract_validation": (
            validation_payload
            if validation_payload is not None
            else {"status": "missing", "reason_code": "source_contract_validation_missing"}
        ),
        "_verified_source_contract_model": verified_source_contract,
    }


def _payload(value: object) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(mode="json", exclude_none=True)
        return dict(dumped) if isinstance(dumped, Mapping) else {}
    return {}


def _mapping_list(value: object) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [dict(value)]
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [dict(item) for item in value if isinstance(item, Mapping)]
    return []


def _text_list(value: object) -> list[str]:
    if value is None:
        return []
    values = (
        value
        if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray)
        else (value,)
    )
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = _text(item)
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _source_family_for_binding(
    spec: DataRequirementSpec,
    binding: Mapping[str, Any],
) -> str:
    explicit = _text(binding.get("source_family"))
    if explicit:
        return explicit
    if spec.required_data_families:
        return spec.required_data_families[0]
    construct_ref = _text(binding.get("construct_ref")).removeprefix("construct:")
    return construct_ref or "capability_graph"


def _coerce_spec(spec: DataRequirementSpec | Mapping[str, Any]) -> DataRequirementSpec:
    if isinstance(spec, DataRequirementSpec):
        return spec
    return DataRequirementSpec.model_validate(spec)


def _candidate_occurrence_requirement_identity(
    requirement_id: str,
) -> tuple[str, str] | None:
    """Read the exact compiler-owned candidate occurrence identity suffix."""

    match = re.search(
        r":candidate:([a-z][a-z0-9_]*):(sha256:[0-9a-f]{64})$",
        requirement_id,
    )
    if match is None:
        return None
    return match.group(1), match.group(2)


def _count(bindings: Sequence[Mapping[str, Any]], status: str) -> int:
    return sum(1 for item in bindings if item.get("binding_status") == status)


def _text_set(value: object) -> set[str]:
    if value is None:
        return set()
    raw_values = value if isinstance(value, (list, tuple, set)) else (value,)
    return {text for item in raw_values if (text := _text(item))}


def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


__all__ = [
    "FABRIC_DATA_REQUIREMENT_BINDINGS_SCHEMA_VERSION",
    "build_source_contract_requirement_bindings",
    "project_data_requirement_to_catalog_needs",
    "validate_catalog_candidate_fetch_plans",
]
