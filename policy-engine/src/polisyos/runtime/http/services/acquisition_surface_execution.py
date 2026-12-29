"""Production World Bank WDI binding for one verified acquisition route."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn, Protocol, Self, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

import polisyos.fabric.data_plane as fabric_data_plane
from polisyos.core import canon
from polisyos.data_forge import read_api as data_forge_read_api
from polisyos.runtime.quality.acquisition_executor import (
    LiveAcquisitionExecutionError,
    LiveCatalogExecutionConstraints,
    SemanticEpochAdmissionResolutionError,
    execute_live_catalog_acquisition,
    require_live_catalog_constraints_within_authority_scope,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.core.artifacts import ArtifactRef, ArtifactStore
    from polisyos.runtime.http.services.acquisition_action_service import (
        AcquisitionOwnerExecutionResult,
    )
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
    from polisyos.runtime.quality.acquisition_executor import (
        _PreparedLiveCatalogAuthorization,
    )
    from polisyos.runtime.quality.acquisition_measurement_handoff import (
        MeasurementAcquisitionOutcome,
    )
    from polisyos.runtime.quality.acquisition_planner import AcquisitionActionRecord
    from polisyos.runtime.quality.acquisition_route_loop import (
        NativeDerivationInputsPending,
        NativePaidInputAdmissionSelection,
        VerifiedAcquisitionRouteClosure,
        VerifiedCandidateExperimentOrigin,
        _NativeRouteHistoryRead,
    )
    from polisyos.runtime.quality.acquisition_world_growth import (
        AcquisitionCandidateSourceRoute,
        AcquisitionWorldGrowthBridge,
        AcquisitionWorldGrowthConfig,
        AcquisitionWorldGrowthReceipt,
    )
    from polisyos.runtime.quality.epoch_deployment import EpochDeployment
    from polisyos.runtime.quality.semantic_epoch import PersistedSemanticEpochProductionReceipt

    from .control_plane_store import AcquisitionActionHeadRecord


class _CanonicalAcquisitionAuthority(Protocol):
    registry_path: Path

    def resolve(self, entry_id: str) -> object: ...

    def resolve_live_harness_receipt(self, entry_id: str, attempt_id: str) -> object: ...


class _AcquisitionAuthorityRegistry(Protocol):
    entries: tuple[Any, ...]
    content_sha256: str
    baseline_content_sha256: str
    l5_measurement_registry_sha256: str


class _AcquisitionAuthorityProvision(Protocol):
    provision_id: str
    baseline_content_sha256: str
    baseline_owner_ref: str
    l5_measurement_registry_content_sha256: str
    l5_measurement_registry_owner_ref: str
    live_harness_receipts: tuple[Any, ...]


class _ArtifactReference(Protocol):
    artifact_id: object


class _LiveSourceExecutionEvidence(Protocol):
    raw_artifact_id: object
    evidence_bundle_ref: _ArtifactReference
    data_snapshot_ref: _ArtifactReference
    normalized_data_artifact_id: object


class _LiveVariableSource(Protocol):
    """Source fields needed before a route identity exists."""

    planner_record: Any
    design_problem_basis: Any


_CATALOG_API: Any = data_forge_read_api.catalog
ResolvedAcquisitionAuthority: Any = _CATALOG_API.ResolvedAcquisitionAuthority
ResolvedLiveHarnessReceipt: Any = _CATALOG_API.ResolvedLiveHarnessReceipt

_RUNTIME_SUBTREE = Path("runtime/acquisition/worldbank-wdi")
_SHA256_PATTERN = r"^sha256:[0-9a-f]{64}$"
WORLD_BANK_WDI_ROUTE_BINDING_SCHEMA_VERSION = (
    "polisyos.runtime.world_bank_wdi_route_execution_binding.v1"
)
WORLD_BANK_WDI_CONNECTOR_ID = "worldbank.wdi"
_PAID_LIVE_ATTEMPT_LEASE_SCHEMA_VERSION = "polisyos.runtime.paid_live_attempt_lease.v2"


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WorldBankWDIRouteExecutionBinding(_StrictModel):
    """One content-bound route, authority entry, and provisioned live attempt."""

    schema_version: Literal["polisyos.runtime.world_bank_wdi_route_execution_binding.v1"] = (
        "polisyos.runtime.world_bank_wdi_route_execution_binding.v1"
    )
    binding_id: str = Field(pattern=r"^acquisition-route-binding:sha256:[0-9a-f]{64}$")
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    route_id: str = Field(pattern=_SHA256_PATTERN)
    target_variable: str = Field(min_length=1)
    authority_entry_id: str = Field(pattern=r"^acquisition-authority:sha256:[0-9a-f]{64}$")
    authority_provision_id: str = Field(
        pattern=r"^acquisition-authority-provision:sha256:[0-9a-f]{64}$"
    )
    authority_provision_content_sha256: str = Field(pattern=_SHA256_PATTERN)
    authority_registry_content_sha256: str = Field(pattern=_SHA256_PATTERN)
    connector_id: Literal["worldbank.wdi"] = "worldbank.wdi"
    attempt_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]+$")
    harness_receipt_content_sha256: str = Field(pattern=_SHA256_PATTERN)
    carrier_receipt_sha256: str = Field(pattern=_SHA256_PATTERN)
    constraints: LiveCatalogExecutionConstraints

    @model_validator(mode="after")
    def _identity_is_recomputed(self) -> Self:
        expected = "acquisition-route-binding:" + fabric_data_plane.content_sha256(
            self.identity_payload()
        )
        if self.binding_id != expected:
            raise ValueError("route execution binding identity must be recomputed")
        return self

    def identity_payload(self) -> dict[str, object]:
        """Return the projection defining this exact executable binding."""

        return {
            key: value for key, value in self.model_dump(mode="json").items() if key != "binding_id"
        }


class _WorldBankWDIAttemptLease(_StrictModel):
    schema_version: Literal["polisyos.runtime.world_bank_wdi_attempt_lease.v1"] = (
        "polisyos.runtime.world_bank_wdi_attempt_lease.v1"
    )
    binding: WorldBankWDIRouteExecutionBinding


class _PaidLiveAttemptLease(_StrictModel):
    """One paid route binding and its independently prepared Fabric authorization."""

    schema_version: Literal["polisyos.runtime.paid_live_attempt_lease.v2"] = (
        _PAID_LIVE_ATTEMPT_LEASE_SCHEMA_VERSION
    )
    binding_id: str = Field(pattern=r"^acquisition-route-binding:sha256:[0-9a-f]{64}$")
    authority_entry_id: str = Field(pattern=r"^acquisition-authority:sha256:[0-9a-f]{64}$")
    authority_provision_content_sha256: str = Field(pattern=_SHA256_PATTERN)
    authorization: fabric_data_plane.LiveExecutionAuthorization
    content_sha256: str = Field(pattern=_SHA256_PATTERN)

    @model_validator(mode="after")
    def _identity_is_recomputed(self) -> Self:
        payload = self.model_dump(mode="json", exclude={"content_sha256"})
        if self.content_sha256 != fabric_data_plane.content_sha256(payload):
            raise ValueError("paid live attempt lease identity must be recomputed")
        if not self.authorization.authorized:
            raise ValueError("paid live attempt lease requires a selected Fabric authorization")
        return self


_ATTEMPT_LEASE_ADAPTER: TypeAdapter[_WorldBankWDIAttemptLease | _PaidLiveAttemptLease] = (
    TypeAdapter(
        Annotated[
            _WorldBankWDIAttemptLease | _PaidLiveAttemptLease, Field(discriminator="schema_version")
        ]
    )
)


def resolve_world_bank_wdi_route_execution_bindings(
    *,
    closure: VerifiedAcquisitionRouteClosure,
    authority: _CanonicalAcquisitionAuthority,
    registry: _AcquisitionAuthorityRegistry,
    provision: _AcquisitionAuthorityProvision,
    provision_content_sha256: str,
    artifact_store: ArtifactStore | None = None,
) -> tuple[WorldBankWDIRouteExecutionBinding, ...]:
    """Resolve one current data route into exact provisioned WDI attempt bindings."""

    variable_id, entry_id, constraints, attempts = _resolve_world_bank_wdi_source_attempts(
        source=closure,
        authority=authority,
        registry=registry,
        provision=provision,
        provision_content_sha256=provision_content_sha256,
        artifact_store=artifact_store,
    )
    bindings: list[WorldBankWDIRouteExecutionBinding] = []
    for attempt, receipt in attempts:
        payload = {
            "schema_version": WORLD_BANK_WDI_ROUTE_BINDING_SCHEMA_VERSION,
            "tenant_id": closure.tenant_id,
            "cell_id": closure.cell_id,
            "run_id": closure.run_id,
            "route_id": closure.route_id,
            "target_variable": variable_id,
            "authority_entry_id": entry_id,
            "authority_provision_id": provision.provision_id,
            "authority_provision_content_sha256": provision_content_sha256,
            "authority_registry_content_sha256": registry.content_sha256,
            "connector_id": WORLD_BANK_WDI_CONNECTOR_ID,
            "attempt_id": attempt.attempt_id,
            "harness_receipt_content_sha256": receipt.receipt_content_sha256,
            "carrier_receipt_sha256": receipt.carrier_receipt_sha256,
            "constraints": constraints.model_dump(mode="json"),
        }
        bindings.append(
            WorldBankWDIRouteExecutionBinding(
                **payload,
                binding_id=(
                    "acquisition-route-binding:" + fabric_data_plane.content_sha256(payload)
                ),
            )
        )
    return tuple(bindings)


def _resolve_world_bank_wdi_source_attempts(
    *,
    source: _LiveVariableSource,
    authority: _CanonicalAcquisitionAuthority,
    registry: _AcquisitionAuthorityRegistry,
    provision: _AcquisitionAuthorityProvision,
    provision_content_sha256: str,
    artifact_store: ArtifactStore | None = None,
) -> tuple[str, str, LiveCatalogExecutionConstraints, tuple[tuple[Any, Any], ...]]:
    """Resolve exact provisioned source attempts before any route ID is needed."""

    variable_id = _require_live_variable_route(source, artifact_store=artifact_store)
    from polisyos.runtime.quality.acquisition_route_loop import VerifiedAcquisitionRouteClosure

    offer = source.ordinary_offer if type(source) is VerifiedAcquisitionRouteClosure else None
    native_provider = None
    supplier = None
    if type(source) is VerifiedAcquisitionRouteClosure:
        native_scope = source.native_derivation_leaf_scope
        configured_native_provider = source.native_derivation_leaf_provider
        if (native_scope is None) != (configured_native_provider is None):
            raise LiveAcquisitionExecutionError("native_leaf_provider_scope_incomplete")
        if native_scope is not None and configured_native_provider is not None:
            if artifact_store is None:
                raise LiveAcquisitionExecutionError("native_leaf_provider_store_missing")
            from polisyos.runtime.quality.acquisition_planner import load_n7_derivation_bundle

            try:
                selected_bundle = load_n7_derivation_bundle(
                    artifact_store, native_scope.derivation_bundle_ref
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                from polisyos.core.artifacts import raise_artifact_read_access_error

                raise_artifact_read_access_error(exc)
                raise LiveAcquisitionExecutionError(
                    "native_leaf_provider_bundle_unavailable",
                    type(exc).__name__,
                ) from exc
            if selected_bundle.schema_version != "policyos.runtime.n7_derivation_bundle.v3":
                # The exact supplier bridge is V3-only; leave the established
                # V1/V2 source-route behavior intact.
                configured_native_provider = None
            else:
                native_provider = configured_native_provider
        if native_provider is not None:
            if native_scope is None:
                raise LiveAcquisitionExecutionError("native_leaf_provider_scope_missing")
            from polisyos.core.artifacts import artifact_ref_identity_key

            if artifact_ref_identity_key(native_provider.supplier_ref) != artifact_ref_identity_key(
                native_scope.selected_supplier_ref
            ):
                raise LiveAcquisitionExecutionError("native_leaf_provider_scope_mismatch")
            try:
                supplier = data_forge_read_api.catalog.load_acquisition_supplier_declaration(
                    artifact_store, native_provider.supplier_ref
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                from polisyos.core.artifacts import raise_artifact_read_access_error

                raise_artifact_read_access_error(exc)
                raise LiveAcquisitionExecutionError(
                    "native_leaf_provider_declaration_unavailable",
                    type(exc).__name__,
                ) from exc
            if (
                supplier.entry.entry_id != native_provider.authority_entry_id
                or supplier.connector_id != native_provider.connector_id
                or supplier.entry.target_variable != variable_id
            ):
                raise LiveAcquisitionExecutionError("native_leaf_provider_declaration_mismatch")
    if supplier is None and offer is not None:
        if artifact_store is None:
            raise LiveAcquisitionExecutionError("ordinary_acquisition_offer_store_missing")
        supplier = data_forge_read_api.catalog.load_acquisition_supplier_declaration(
            artifact_store, offer.supplier_ref
        )
    entries = tuple(
        entry
        for entry in registry.entries
        if entry.source_lane == "live_fetch"
        and entry.target_variable == variable_id
        and (supplier is None or entry.entry_id == supplier.entry.entry_id)
    )
    if len(entries) != 1:
        code = (
            "live_route_authority_entry_missing"
            if not entries
            else "live_route_authority_entry_ambiguous"
        )
        raise LiveAcquisitionExecutionError(code, variable_id)
    entry = entries[0]
    try:
        resolved = ResolvedAcquisitionAuthority.model_validate(authority.resolve(entry.entry_id))
    except Exception as exc:
        raise LiveAcquisitionExecutionError(
            "live_route_authority_entry_unresolved",
            type(exc).__name__,
        ) from exc
    if resolved.entry != entry:
        raise LiveAcquisitionExecutionError("live_route_authority_entry_drift", entry.entry_id)
    if supplier is not None and (
        resolved.entry != supplier.entry
        or resolved.registration.connector_id != supplier.connector_id
        or resolved.upstream_catalog_projection_sha256
        != supplier.upstream_catalog_projection_sha256
    ):
        code = (
            "native_leaf_authority_execution_scope_changed"
            if native_provider is not None
            else "ordinary_acquisition_offer_execution_scope_changed"
        )
        raise LiveAcquisitionExecutionError(code)
    if (
        resolved.registry_content_sha256 != registry.content_sha256
        or resolved.baseline_content_sha256 != registry.baseline_content_sha256
    ):
        raise LiveAcquisitionExecutionError(
            "live_route_authority_registry_drift",
            entry.entry_id,
        )
    if (
        resolved.authority_provision_id != provision.provision_id
        or resolved.authority_provision_content_sha256 != provision_content_sha256
        or provision.baseline_content_sha256 != registry.baseline_content_sha256
        or provision.l5_measurement_registry_content_sha256
        != registry.l5_measurement_registry_sha256
    ):
        raise LiveAcquisitionExecutionError(
            "live_route_authority_provision_drift",
            entry.entry_id,
        )
    if resolved.registration.connector_id != WORLD_BANK_WDI_CONNECTOR_ID:
        raise LiveAcquisitionExecutionError(
            "live_route_connector_family_out_of_scope",
            resolved.registration.connector_id,
        )

    constraints = _constraints_from_live_variable_route(source)
    require_live_catalog_constraints_within_authority_scope(entry, constraints)
    attempt_provisions = tuple(
        candidate
        for candidate in provision.live_harness_receipts
        if candidate.entry_id == entry.entry_id
    )
    if not attempt_provisions:
        raise LiveAcquisitionExecutionError(
            "live_route_authority_attempt_missing",
            entry.entry_id,
        )

    attempts: list[tuple[Any, Any]] = []
    for attempt in attempt_provisions:
        try:
            receipt = ResolvedLiveHarnessReceipt.model_validate(
                authority.resolve_live_harness_receipt(entry.entry_id, attempt.attempt_id)
            )
        except Exception as exc:
            raise LiveAcquisitionExecutionError(
                "live_route_authority_attempt_unresolved",
                f"{attempt.attempt_id}:{type(exc).__name__}",
            ) from exc
        if (
            receipt.entry_id != entry.entry_id
            or receipt.attempt_id != attempt.attempt_id
            or receipt.receipt_owner_ref != attempt.receipt_owner_ref
            or receipt.receipt_content_sha256 != attempt.receipt_content_sha256
        ):
            raise LiveAcquisitionExecutionError(
                "live_route_authority_attempt_drift",
                attempt.attempt_id,
            )
        attempts.append((attempt, receipt))
    return variable_id, entry.entry_id, constraints, tuple(attempts)


def _require_n7_generic_fallback_variable_route(
    closure: _LiveVariableSource, record: AcquisitionActionRecord
) -> str:
    """Replay the selected L1 source through its N7 generic planner fallback."""
    from polisyos.runtime.quality.acquisition_route_loop import (
        VerifiedAcquisitionRouteClosure,
    )
    from polisyos.runtime.quality.generation_cycle import (
        _n7_generic_fallback_source_record_matches,
        _n7_requirement_family,
    )

    if type(closure) is not VerifiedAcquisitionRouteClosure:
        raise LiveAcquisitionExecutionError("live_route_generic_fallback_owner_unverified")

    source_cycle = closure.route_source_cycle
    requirement = source_cycle.value_port.acquisition_requirement
    if requirement is None:
        raise LiveAcquisitionExecutionError("live_route_generic_fallback_source_missing")
    requirement_gap_type = getattr(requirement.gap_type, "value", requirement.gap_type)
    requirement_family = getattr(
        requirement.requirement_family, "value", requirement.requirement_family
    )
    if (
        requirement.requirement_schema_version != "policyos.runtime.l1_variable_availability_gap.v1"
        or requirement_gap_type != "data_snapshot_release"
        or requirement_family != "data_requirement"
        # This generic scenario-family row is executed by the public registry
        # connector; the direct L1 route keeps its snapshot-build strategy gate.
        or getattr(record.recommended_strategy, "value", record.recommended_strategy)
        != "public_registry"
    ):
        raise LiveAcquisitionExecutionError("live_route_generic_fallback_source_shape_invalid")

    family = _n7_requirement_family(requirement)
    if family is None or not _n7_generic_fallback_source_record_matches(requirement, record):
        raise LiveAcquisitionExecutionError("live_route_generic_fallback_source_unbound")

    report = source_cycle.acquisition_routing_report
    if report is None or report != closure.planner_report:
        raise LiveAcquisitionExecutionError("live_route_generic_fallback_report_mismatch")
    if sum(row == record for row in report.acquisition_records) != 1:
        raise LiveAcquisitionExecutionError("live_route_generic_fallback_record_not_selected")
    return family


def _require_live_variable_route(
    closure: _LiveVariableSource, *, artifact_store: ArtifactStore | None = None
) -> str:
    record = closure.planner_record
    gap_type = getattr(record.gap_type, "value", record.gap_type)
    recommended_strategy = getattr(
        record.recommended_strategy,
        "value",
        record.recommended_strategy,
    )
    role_gap = (
        record.requirement_schema_version
        == "policyos.runtime.registered_derivation_role_input_gap.v1"
    )
    generic_fallback = (
        record.requirement_schema_version == "policyos.data_requirement_spec.v1"
        and gap_type == "scenario_source_family"
        and record.requirement_family == "data_requirement"
    )
    if generic_fallback:
        return _require_n7_generic_fallback_variable_route(closure, record)
    invalid_shape_fields: list[str] = []
    if gap_type != "data_snapshot_release":
        invalid_shape_fields.append("gap_type")
    if record.requirement_family != "data_requirement":
        invalid_shape_fields.append("requirement_family")
    if (
        record.requirement_schema_version != "policyos.runtime.l1_variable_availability_gap.v1"
        and not role_gap
    ):
        invalid_shape_fields.append("requirement_schema_version")
    if recommended_strategy != "production_snapshot_build":
        invalid_shape_fields.append("recommended_strategy")
    if invalid_shape_fields:
        raise LiveAcquisitionExecutionError(
            "live_route_requirement_shape_invalid",
            f"invalid_fields={','.join(invalid_shape_fields)}",
        )
    fields = tuple(record.missing_requirement_fields)
    prefix = "canonical_variable_observations:"
    if len(fields) != 1 or not fields[0].startswith(prefix):
        raise LiveAcquisitionExecutionError("live_route_variable_requirement_invalid")
    variable_id = fields[0].removeprefix(prefix)
    if not variable_id or variable_id.strip() != variable_id:
        raise LiveAcquisitionExecutionError("live_route_variable_requirement_invalid")
    if role_gap:
        from polisyos.core.artifacts import raise_artifact_read_access_error

        try:
            replayed_variable = _require_registered_native_role_route(
                closure, artifact_store=artifact_store
            )
        except LiveAcquisitionExecutionError:
            raise
        except Exception as exc:
            raise_artifact_read_access_error(exc)
            raise LiveAcquisitionExecutionError(
                "native_registered_role_input_refused", str(exc)
            ) from exc
        if replayed_variable != variable_id:
            raise LiveAcquisitionExecutionError("native_role_variable_source_mismatch")
    return variable_id


def _require_registered_native_role_route(
    closure: _LiveVariableSource, *, artifact_store: ArtifactStore | None
) -> str:
    """Replay the selected registered role without asserting Catalog absence.

    A role requests an unbound input; it is not an L1 availability observation.
    The source owner's exact declaration supplies its variable identity. Native
    route and action owners independently establish current permission and cost.
    """
    from polisyos.core.artifacts import artifact_ref_identity_key
    from polisyos.runtime.quality.acquisition_planner import (
        _n7_load_configured_candidate_port_source,
        load_n7_derivation_bundle,
    )
    from polisyos.runtime.quality.acquisition_route_loop import VerifiedAcquisitionRouteClosure
    from polisyos.runtime.quality.n7_native_derivation_resolver import (
        validate_registered_derivation_role_input_gap,
        validate_registered_n7_v3_role_input_gap,
    )

    if type(closure) is not VerifiedAcquisitionRouteClosure or artifact_store is None:
        raise LiveAcquisitionExecutionError("native_role_route_owner_not_established")
    scope = closure.native_derivation_leaf_scope
    provider = closure.native_derivation_leaf_provider
    if scope is None or provider is None:
        raise LiveAcquisitionExecutionError("native_role_route_selection_missing")
    bundle = load_n7_derivation_bundle(artifact_store, scope.derivation_bundle_ref)
    source = _n7_load_configured_candidate_port_source(
        artifact_store, scope.configured_port_source_ref
    )
    if (
        bundle.schema_version
        not in {
            "policyos.runtime.n7_derivation_bundle.v2",
            "policyos.runtime.n7_derivation_bundle.v3",
        }
        or source.schema_version != "policyos.runtime.n7_configured_candidate_port_source.v3"
        or source.derivation_bundle_ref is None
        or artifact_ref_identity_key(source.derivation_bundle_ref)
        != artifact_ref_identity_key(scope.derivation_bundle_ref)
        or artifact_ref_identity_key(bundle.obligation_set_ref)
        != artifact_ref_identity_key(scope.obligation_set_ref)
        or artifact_ref_identity_key(source.model_input_obligation_set_ref)
        != artifact_ref_identity_key(bundle.obligation_set_ref)
        or artifact_ref_identity_key(source.model_input_obligation_ref)
        != artifact_ref_identity_key(bundle.model_input_obligation_ref)
        or artifact_ref_identity_key(source.model_input_routing_report_ref)
        != artifact_ref_identity_key(bundle.model_input_routing_report_ref)
    ):
        raise LiveAcquisitionExecutionError("native_role_route_source_selection_mismatch")
    nodes = tuple(node for node in bundle.source_nodes if node.node_id == scope.source_node_id)
    if len(nodes) != 1 or nodes[0].requirement_gap is None:
        raise LiveAcquisitionExecutionError("native_role_route_leaf_missing")
    node = nodes[0]
    gap = node.requirement_gap
    if (
        gap.requirement_gap_id != scope.requirement_gap_id
        or gap.requirement_gap_id != closure.planner_record.gap_id
        or gap.compiled_requirement_ref != scope.compiled_requirement_ref
        or gap.compiled_requirement_ref != closure.planner_record.compiled_requirement_ref
        or provider.source_node_id != node.node_id
        or artifact_ref_identity_key(provider.supplier_ref)
        != artifact_ref_identity_key(scope.selected_supplier_ref)
        or artifact_ref_identity_key(provider.supplier_ref)
        not in {
            artifact_ref_identity_key(alternative.supplier_ref)
            for alternative in node.supplier_alternatives
        }
    ):
        raise LiveAcquisitionExecutionError("native_role_route_leaf_selection_mismatch")
    if bundle.schema_version == "policyos.runtime.n7_derivation_bundle.v3":
        try:
            return validate_registered_n7_v3_role_input_gap(
                artifact_store,
                bundle,
                node,
                gap,
                supplier_ref=provider.supplier_ref,
                authority_entry_id=provider.authority_entry_id,
                connector_id=provider.connector_id,
                expected_country_code=closure.design_problem_basis.jurisdiction_time.region,
                expected_data_time=closure.design_problem_basis.jurisdiction_time.data_time,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            from polisyos.core.artifacts import raise_artifact_read_access_error

            raise_artifact_read_access_error(exc)
            raise LiveAcquisitionExecutionError(
                "native_registered_graph_role_input_refused", str(exc)
            ) from exc
    return validate_registered_derivation_role_input_gap(
        artifact_store,
        gap,
        supplier_ref=provider.supplier_ref,
        authority_entry_id=provider.authority_entry_id,
        connector_id=provider.connector_id,
        expected_registered_profile_ref=bundle.registered_profile_ref,
        expected_obligation_set_ref=bundle.obligation_set_ref,
        expected_target_obligation_ref=bundle.model_input_obligation_ref,
        expected_routing_report_ref=bundle.model_input_routing_report_ref,
    )


def _constraints_from_live_variable_route(
    closure: _LiveVariableSource,
) -> LiveCatalogExecutionConstraints:
    semantics = closure.design_problem_basis.jurisdiction_time
    country_code = semantics.region
    data_time = semantics.data_time
    if not re.fullmatch(r"[A-Z]{3}", country_code):
        raise LiveAcquisitionExecutionError("live_route_country_scope_invalid", country_code)
    if not re.fullmatch(r"[0-9]{4}", data_time):
        raise LiveAcquisitionExecutionError("live_route_data_time_invalid", data_time)
    year = int(data_time)
    try:
        return LiveCatalogExecutionConstraints(
            country_code=country_code,
            start_year=year,
            end_year=year,
            page_size=1_000,
            max_response_bytes=65_536,
            max_decompressed_bytes=65_536,
            timeout_cap_seconds=15.0,
            heartbeat_cap_seconds=5.0,
        )
    except ValueError as exc:
        raise LiveAcquisitionExecutionError(
            "live_route_execution_constraints_invalid",
            type(exc).__name__,
        ) from exc


def _route_scope_token(binding: WorldBankWDIRouteExecutionBinding) -> str:
    """Return the canonical, opaque token for one tenant/cell route scope."""

    scope = {
        "schema_version": "polisyos.runtime.world_bank_wdi_route_storage_scope.v1",
        "tenant_id": binding.tenant_id,
        "cell_id": binding.cell_id,
        "run_id": binding.run_id,
        "route_id": binding.route_id,
    }
    return hashlib.sha256(canon.to_canonical_bytes(scope)).hexdigest()


def _connector_cache_namespace(binding: WorldBankWDIRouteExecutionBinding) -> str:
    """Place the cache index under this bound route while CAS blobs stay shared."""

    return f"connector_cache/routes/{_route_scope_token(binding)}"


class _AdmissionBasisUnverifiedError(ValueError):
    """The mutable baseline for a subsequent measurement cannot be verified."""


class WorldBankWDIAcquisitionExecutionPort:
    """Lease and execute one canonical WDI attempt for an exact tenant-bound route."""

    def __init__(
        self,
        *,
        authority: _CanonicalAcquisitionAuthority,
        registry: _AcquisitionAuthorityRegistry,
        provision: _AcquisitionAuthorityProvision,
        provision_content_sha256: str,
        runtime_state_root: Path,
        artifact_store: ArtifactStore,
        executor: Callable[..., _LiveSourceExecutionEvidence] | None = None,
        world_growth_bridge: AcquisitionWorldGrowthBridge | None = None,
    ) -> None:
        catalog_api: Any = data_forge_read_api.catalog
        if type(authority) is not catalog_api.CanonicalAcquisitionAuthority:
            raise TypeError("live acquisition authority owner must be canonical")
        if type(registry) is not catalog_api.AcquisitionAuthorityRegistry:
            raise TypeError("live acquisition registry owner must be canonical")
        if type(provision) is not catalog_api.AcquisitionAuthorityProvision:
            raise TypeError("live acquisition provision owner must be canonical")
        if executor is not None and not callable(executor):
            raise TypeError("live acquisition executor must be callable")
        root = Path(runtime_state_root).resolve()
        if root == root.parent:
            raise ValueError("live acquisition runtime root cannot be a filesystem root")
        self._authority = authority
        self._registry = registry
        self._provision = provision
        self._provision_content_sha256 = provision_content_sha256
        self._runtime_state_root = root
        self._artifact_store = artifact_store
        self._executor = executor
        if world_growth_bridge is not None:
            from polisyos.runtime.quality.acquisition_world_growth import (
                AcquisitionWorldGrowthBridge,
            )

            if type(world_growth_bridge) is not AcquisitionWorldGrowthBridge:
                raise TypeError("acquisition world growth bridge must be production-owned")
            if world_growth_bridge.artifact_store is not artifact_store:
                raise ValueError("acquisition_world_growth_runtime_store_mismatch")
            if world_growth_bridge.authority is not authority:
                raise ValueError("acquisition_world_growth_authority_mismatch")
        self._world_growth_bridge = world_growth_bridge

    def read_paid_native_action_attempt(
        self, closure: VerifiedAcquisitionRouteClosure, *, action_job_id: str
    ) -> ArtifactRef | None:
        """Reopen a completed exact provider call without reserving or fetching."""
        bridge = self._world_growth_bridge
        if bridge is None:
            return None
        return bridge.read_paid_native_action_attempt(closure, action_job_id=action_job_id)

    def select_prior_paid_native_input_admission(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        *,
        selected_history: _NativeRouteHistoryRead | None = None,
    ) -> NativePaidInputAdmissionSelection | None:
        """Read the installed native owner's unique independently replayed purchase."""
        bridge = self._world_growth_bridge
        if bridge is None:
            if selected_history is not None:
                raise ValueError("native_paid_input_admission_history_owner_missing")
            return None
        return bridge.select_prior_paid_native_input_admission(
            closure, selected_history=selected_history
        )

    def _require_native_quote_or_paid_attempt(
        self, closure: VerifiedAcquisitionRouteClosure, *, allow_paid: bool = True
    ) -> None:
        """An expired quote never authorizes a fresh transport call or spend."""
        if closure.native_derivation_leaf_scope is None:
            return
        bridge = self._world_growth_bridge
        if closure.prior_paid_input_admission is not None:
            if not allow_paid:
                raise LiveAcquisitionExecutionError(
                    "native_paid_input_admission_fresh_io_forbidden"
                )
            if bridge is None:
                raise LiveAcquisitionExecutionError("native_paid_input_admission_owner_missing")
            bridge.require_prior_paid_native_input_admission(closure)
            return
        from datetime import UTC, datetime

        from polisyos.runtime.quality.acquisition_planner import (
            load_native_derivation_leaf_cost_profile,
        )

        profile = load_native_derivation_leaf_cost_profile(
            self._artifact_store, closure.owner_declared_profile_ref
        )
        adopted = False
        if bridge is not None:
            rows = tuple(
                row
                for row in bridge.config.native_derivation_routes
                if row.key
                == (closure.tenant_id, closure.cell_id, closure.run_id, closure.source_job_id)
            )
            adopted = len(rows) == 1 and any(
                ref == closure.owner_declared_profile_ref
                for ref in rows[0].owner_declared_cost_profile_refs
            )
        if adopted and profile.effective_at <= datetime.now(UTC) < profile.expires_at:
            return
        if not allow_paid or bridge is None or bridge.action_head_sink is None:
            raise LiveAcquisitionExecutionError("native_leaf_quote_expired_before_fetch")
        snapshot = bridge.action_head_sink.current_action_outcome(
            tenant_id=closure.tenant_id,
            cell_id=closure.cell_id,
            run_id=closure.run_id,
            source_job_id=closure.source_job_id,
            route_id=closure.route_id,
        )
        if (
            snapshot is None
            or self.read_paid_native_action_attempt(closure, action_job_id=snapshot.head.job_id)
            is None
        ):
            raise LiveAcquisitionExecutionError("native_leaf_quote_expired_before_fetch")

    def require_route_ready(self, closure: VerifiedAcquisitionRouteClosure) -> None:
        """Require fresh transport, deferred admission, or a verified duplicate check."""

        bridge = self._world_growth_bridge
        self._require_native_quote_or_paid_attempt(closure)
        if bridge is not None and bridge.candidate_source_selection(closure) is not None:
            if not callable(getattr(bridge, "complete_candidate_reentry", None)):
                raise LiveAcquisitionExecutionError("candidate_reentry_owner_not_available")
            bridge.candidate_source_reentry_preflight(closure=closure)
        bindings = resolve_world_bank_wdi_route_execution_bindings(
            closure=closure,
            authority=self._authority,
            registry=self._registry,
            provision=self._provision,
            provision_content_sha256=self._provision_content_sha256,
            artifact_store=self._artifact_store,
        )
        if closure.native_derivation_leaf_scope is not None:
            if self._world_growth_bridge is None:
                raise LiveAcquisitionExecutionError("native_derivation_provider_owner_unavailable")
            self._world_growth_bridge.require_native_derivation_provider_bindings(closure, bindings)
        candidate_selection = (
            bridge.candidate_source_selection(closure) if bridge is not None else None
        )
        for binding in bindings:
            resolved = self._authority.resolve(binding.authority_entry_id)
            if (
                _CATALOG_API.resolve_source_observation_class(resolved)
                is _CATALOG_API.ObservationProvenanceClass.MODEL_OUTPUT
                and candidate_selection is None
            ):
                raise LiveAcquisitionExecutionError("candidate_source_owner_not_configured")
        if bridge is not None:
            selection = candidate_selection
            if selection is not None:
                from polisyos.runtime.quality.candidate_acquisition_source import (
                    validate_candidate_acquisition_selection,
                )

                basis = closure.planner_report.requirement_basis_binding
                if basis is None:
                    raise LiveAcquisitionExecutionError("candidate_compiler_basis_missing")
                for binding in bindings:
                    _candidate, resolved = validate_candidate_acquisition_selection(
                        self._artifact_store,
                        requirement_basis_binding=basis,
                        compiled_requirement_ref=selection.compiled_requirement_ref,
                        requirement_id=selection.requirement_id,
                        candidate_digest=selection.candidate_digest,
                        authority=bridge.authority,
                        entry_id=binding.authority_entry_id,
                        target_slot_id=selection.target_slot_id,
                        country_code=selection.country_code,
                        year=selection.year,
                        population=selection.population,
                    )
                    bridge.validate_candidate_source_world_scope(closure=closure, resolved=resolved)
        if bridge is not None and bridge.has_admission_attempt(closure):
            if bridge.has_deferred_admission(closure):
                return
            try:
                if bridge._has_verified_admission_basis(closure):
                    return
            except (SemanticEpochAdmissionResolutionError, ValueError, OSError) as exc:
                raise _AdmissionBasisUnverifiedError(
                    "acquisition_native_admission_unverified"
                ) from exc
            self._raise_attempt_exhausted()
        for binding in bindings:
            if self._execution_claim_path(binding).exists():
                continue
            paid_lease = (
                self._prepare_paid_attempt_lease(binding) if candidate_selection is None else None
            )
            if not self._lease_path(binding).exists() or self._reserved_binding_is_reusable(
                binding, paid_lease=paid_lease
            ):
                return
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionServiceError,
        )

        raise AcquisitionActionServiceError("acquisition_live_attempt_exhausted")

    def prepare_route_execution(self, closure: VerifiedAcquisitionRouteClosure) -> None:
        """Reserve fresh transport only; deferred admission requires a new action authority."""
        self.require_route_ready(closure)
        bridge = self._world_growth_bridge
        if bridge is not None and (
            bridge.candidate_source_selection(closure) is not None
            or closure.native_derivation_leaf_scope is not None
        ):
            # Current source-budget and unit capacity belong to the live
            # worker, before any candidate or Native transport reservation.
            return
        if bridge is not None and bridge.has_admission_attempt(closure):
            return
        self.reserve_route_binding(closure)

    def reserve_route_binding(
        self,
        closure: VerifiedAcquisitionRouteClosure,
    ) -> WorldBankWDIRouteExecutionBinding:
        """Atomically reserve one exact attempt before any authority/provider side effect."""

        binding, _ = self._reserve_current_route_attempt(closure)
        return binding

    def _reserve_current_route_attempt(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        *,
        paid: bool | None = None,
    ) -> tuple[WorldBankWDIRouteExecutionBinding, _PaidLiveAttemptLease | None]:
        self._require_native_quote_or_paid_attempt(closure, allow_paid=False)
        self._require_current_measurement_offer(closure)
        bindings = resolve_world_bank_wdi_route_execution_bindings(
            closure=closure,
            authority=self._authority,
            registry=self._registry,
            provision=self._provision,
            provision_content_sha256=self._provision_content_sha256,
            artifact_store=self._artifact_store,
        )
        if closure.native_derivation_leaf_scope is not None:
            if self._world_growth_bridge is None:
                raise LiveAcquisitionExecutionError("native_derivation_provider_owner_unavailable")
            self._world_growth_bridge.require_native_derivation_provider_bindings(closure, bindings)
        if paid is None:
            bridge = self._world_growth_bridge
            paid = bridge is None or bridge.candidate_source_selection(closure) is None
        return self._reserve_first_route_attempt(bindings, closure=closure, paid=paid)

    def execute(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        *,
        action_phase_ref: str | None = None,
    ) -> AcquisitionOwnerExecutionResult:
        """Execute one bound attempt under native or limited candidate source custody."""

        self.require_route_ready(closure)
        bridge = self._world_growth_bridge
        candidate_selection = (
            bridge.candidate_source_selection(closure) if bridge is not None else None
        )
        if action_phase_ref is not None:
            if bridge is None:
                self._raise_reentry_not_admitted()
            bridge.begin_action(closure, action_phase_ref)
        if bridge is not None and candidate_selection is not None:
            if action_phase_ref is None:
                raise LiveAcquisitionExecutionError("candidate_action_phase_missing")
            from polisyos.scientist import BudgetState

            window = bridge.prepare_candidate_source_budget_window(
                closure=closure, action_phase_ref=action_phase_ref
            )
            probe = BudgetState.model_validate(
                {"limits": {"run": {"key": "run", "max_usd": window.effective_limit_usd}}}
            )
            bridge.candidate_source_reentry_preflight(
                closure=closure, budget_state=probe, reentry_budget_scope=window.scope
            )
        if bridge is not None and closure.native_derivation_leaf_scope is not None:
            if action_phase_ref is None:
                raise LiveAcquisitionExecutionError("native_reentry_action_phase_missing")
            bridge.prepare_native_derivation_reentry_budget(
                closure=closure, action_phase_ref=action_phase_ref
            )
        if bridge is not None and bridge.has_admission_attempt(closure):
            if bridge.has_deferred_admission(closure):
                self._require_current_measurement_offer(closure)
                owner_refs, growth = bridge.resume_deferred_admission(
                    closure, action_phase_ref=action_phase_ref
                )
                return self._admission_result(
                    closure, owner_refs, growth, action_phase_ref=action_phase_ref
                )
            if not bridge._has_verified_admission_basis(closure):
                self._raise_attempt_exhausted()
            owner_refs = bridge.record_measured_no_growth(
                closure, action_phase_ref=action_phase_ref
            )
            return self._admission_result(
                closure, owner_refs, None, action_phase_ref=action_phase_ref
            )
        cas_root = self._runtime_artifact_store_root()
        if candidate_selection is None:
            binding, paid_lease = self._reserve_current_route_attempt(closure, paid=True)
        else:
            binding = self.reserve_route_binding(closure)
            paid_lease = None
        if paid_lease is not None and not self._reserved_binding_is_reusable(
            binding, paid_lease=paid_lease
        ):
            raise LiveAcquisitionExecutionError("live_route_lease_authorization_drift")
        self._require_native_quote_or_paid_attempt(closure, allow_paid=False)
        self._require_current_measurement_offer(closure)
        self._claim_reserved_binding(binding)
        journal_path = self._governed_journal_path(binding)
        cache_namespace = _connector_cache_namespace(binding)
        evidence: _LiveSourceExecutionEvidence
        # Resolution and lease I/O may outlast a short-lived quote. An already
        # paid recovery returned above; this branch begins a new provider call.
        self._require_native_quote_or_paid_attempt(closure, allow_paid=False)
        if self._executor is None:
            evidence = execute_live_catalog_acquisition(
                authority=self._authority,
                entry_id=binding.authority_entry_id,
                attempt_id=binding.attempt_id,
                constraints=binding.constraints,
                journal_path=journal_path,
                cas_root=cas_root,
                artifact_store=self._artifact_store,
                cache_namespace=cache_namespace,
                _expected_authorization=paid_lease.authorization
                if paid_lease is not None
                else None,
            )
        else:
            evidence = self._executor(
                authority=self._authority,
                entry_id=binding.authority_entry_id,
                attempt_id=binding.attempt_id,
                constraints=binding.constraints,
                journal_path=journal_path,
                cas_root=cas_root,
                artifact_store=self._artifact_store,
                cache_namespace=cache_namespace,
            )
        owner_receipt_refs = tuple(
            dict.fromkeys(
                (
                    str(evidence.raw_artifact_id),
                    str(evidence.evidence_bundle_ref.artifact_id),
                    str(evidence.data_snapshot_ref.artifact_id),
                    str(evidence.normalized_data_artifact_id),
                )
            )
        )
        resolved = self._authority.resolve(binding.authority_entry_id)
        source_class = _CATALOG_API.resolve_source_observation_class(resolved)
        current_candidate_selection = (
            bridge.candidate_source_selection(closure) if bridge is not None else None
        )
        if current_candidate_selection != candidate_selection:
            self._raise_reentry_not_admitted()
        if candidate_selection is not None:
            if bridge is None or action_phase_ref is None:
                self._raise_reentry_not_admitted()
            candidate_ref, _receipt = bridge.admit_candidate(
                closure=closure,
                binding=binding,
                evidence=evidence,
                action_phase_ref=action_phase_ref,
            )
            return self._candidate_result(
                candidate_ref, owner_receipt_refs, action_phase_ref=action_phase_ref
            )
        if source_class is _CATALOG_API.ObservationProvenanceClass.MODEL_OUTPUT:
            self._raise_reentry_not_admitted()
        growth = None
        if bridge is not None:
            try:
                self._require_current_measurement_offer(closure)
                growth = bridge.admit(
                    closure=closure,
                    binding_id=binding.binding_id,
                    target_variable=binding.target_variable,
                    evidence=evidence,
                    owner_receipt_refs=owner_receipt_refs,
                    action_phase_ref=action_phase_ref,
                )
            except SemanticEpochAdmissionResolutionError as exc:
                # Unresolved admission is an execution failure, not evidence of
                # a completed negative epoch decision or verified quarantine.
                raise LiveAcquisitionExecutionError(
                    "semantic_epoch_admission_resolution_failed", f"{exc.code}: {exc.detail}"
                ) from exc
        return self._admission_result(
            closure, owner_receipt_refs, growth, action_phase_ref=action_phase_ref
        )

    def preflight_candidate_experiment(
        self,
        *,
        origin: VerifiedCandidateExperimentOrigin,
    ) -> AcquisitionCandidateSourceRoute:
        """Reopen current source/template owners without a job, lease, or source request."""
        from polisyos.runtime.quality.acquisition_route_loop import (
            VerifiedCandidateExperimentOrigin,
        )
        from polisyos.runtime.quality.candidate_acquisition_action import (
            _candidate_experiment_source_selection,
        )

        bridge = self._world_growth_bridge
        if type(origin) is not VerifiedCandidateExperimentOrigin or bridge is None:
            raise LiveAcquisitionExecutionError("candidate_experiment_source_owner_missing")
        try:
            selected = _candidate_experiment_source_selection(bridge, origin)
            self._candidate_experiment_binding(origin=origin, selection=selected)
            evaluation_preflight = bridge.preflight_candidate_experiment_evaluation(
                origin=origin,
                selection=selected,
            )
            from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
                CandidateExperimentEvaluationPreflight,
            )

            if (
                type(evaluation_preflight) is not CandidateExperimentEvaluationPreflight
                or evaluation_preflight.origin != origin
                or evaluation_preflight.selection != selected
                or evaluation_preflight.policy_ref != origin.policy_ref
                or evaluation_preflight.continuation_kind != "candidate_source_reentry_n5"
            ):
                raise ValueError("candidate_experiment_evaluation_preflight_mismatch")
            if not callable(getattr(bridge, "admit_candidate_experiment", None)):
                raise ValueError("candidate_experiment_action_writer_missing")
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise LiveAcquisitionExecutionError(
                "candidate_experiment_preflight_not_established", type(exc).__name__
            ) from exc
        return selected

    def execute_candidate_experiment(
        self,
        *,
        origin: VerifiedCandidateExperimentOrigin,
        action_phase_ref: str,
    ) -> AcquisitionOwnerExecutionResult:
        """Acquire one selected candidate source under current USD, quota and lease owners."""
        from polisyos.runtime.quality.acquisition_route_loop import (
            VerifiedCandidateExperimentOrigin,
        )
        from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
            CandidateUnpricedLiveContext,
        )
        from polisyos.runtime.quality.candidate_acquisition_action import (
            _current_candidate_experiment_action,
        )
        from polisyos.scientist import BudgetState

        bridge = self._world_growth_bridge
        if type(origin) is not VerifiedCandidateExperimentOrigin or bridge is None:
            raise LiveAcquisitionExecutionError("candidate_experiment_source_owner_missing")
        if self._executor is not None:
            raise LiveAcquisitionExecutionError("candidate_experiment_canonical_executor_required")
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionServiceError,
        )

        try:
            selection = self.preflight_candidate_experiment(origin=origin)
            selected, phase, _admission = _current_candidate_experiment_action(
                bridge, origin, action_phase_ref
            )
            if selected != selection or phase.receipt_phase != "executing":
                raise ValueError("candidate_experiment_action_changed")
            service = bridge._source_control_service
            if service is None:
                raise ValueError("candidate_experiment_budget_owner_missing")
            binding, prepared = self._candidate_experiment_binding(
                origin=origin, selection=selection, control_service=service
            )
            self._require_candidate_experiment_attempt_available(binding)
            window = bridge.prepare_candidate_experiment_source_budget_window(
                origin=origin, action_phase_ref=action_phase_ref
            )
            budget_state = BudgetState.model_validate(
                {"limits": {"run": {"key": "run", "max_usd": window.effective_limit_usd}}}
            )
            budget_observer = service.build_candidate_experiment_source_budget_observer(
                origin=origin,
                budget_state=budget_state,
                reentry_budget_scope=window.scope,
            )
            from polisyos.scientist.orchestration.engine import ProducerBudgetObserver

            if type(budget_observer) is not ProducerBudgetObserver:
                raise ValueError("candidate_experiment_budget_observer_untyped")
            context = CandidateUnpricedLiveContext(
                control_service=service,
                scope=origin.policy_scope,
                policy_ref=origin.policy_ref,
                action_phase_ref=action_phase_ref,
                budget_observer=budget_observer,
                budget_state=budget_state,
                experiment_origin=origin,
            )
            if prepared.authorization != self._current_candidate_experiment_authorization(
                service=service, origin=origin, binding=binding
            ):
                raise ValueError("candidate_experiment_live_authorization_changed")
            # Admission is read-only and happens before the transport reservation.
            from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
                reconcile_candidate_unpriced_work,
            )

            reconcile_candidate_unpriced_work(
                control_service=service,
                scope=origin.policy_scope,
                policy_ref=origin.policy_ref,
                action_phase_ref=action_phase_ref,
                live_authorization=prepared.authorization,
                budget_observer=budget_observer,
                budget_state=budget_state,
                experiment_origin=origin,
            )
            cas_root = self._runtime_artifact_store_root()
            if self._reserve_first_fresh((binding,)) != binding:
                raise ValueError("candidate_experiment_attempt_reservation_changed")
            self._claim_reserved_binding(binding)
            evidence = execute_live_catalog_acquisition(
                authority=self._authority,
                entry_id=binding.authority_entry_id,
                attempt_id=binding.attempt_id,
                constraints=binding.constraints,
                journal_path=self._governed_journal_path(binding),
                cas_root=cas_root,
                artifact_store=self._artifact_store,
                cache_namespace=_connector_cache_namespace(binding),
                registry_providers=service._registry_providers,
                candidate_unpriced_context=context,
            )
            candidate_ref, _receipt = bridge.admit_candidate_experiment(
                origin=origin,
                binding=binding,
                evidence=evidence,
                action_phase_ref=action_phase_ref,
            )
            return self._candidate_result(
                candidate_ref,
                (
                    str(evidence.raw_artifact_id),
                    str(evidence.evidence_bundle_ref.artifact_id),
                    str(evidence.data_snapshot_ref.artifact_id),
                    str(evidence.normalized_data_artifact_id),
                ),
                action_phase_ref=action_phase_ref,
            )
        except LiveAcquisitionExecutionError:
            raise
        except AcquisitionActionServiceError:
            raise
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise LiveAcquisitionExecutionError(
                "candidate_experiment_execution_not_established", type(exc).__name__
            ) from exc

    def _candidate_experiment_binding(
        self,
        *,
        origin: VerifiedCandidateExperimentOrigin,
        selection: AcquisitionCandidateSourceRoute,
        control_service: ControlPlaneService | None = None,
    ) -> tuple[WorldBankWDIRouteExecutionBinding, _PreparedLiveCatalogAuthorization]:
        """Bind the current configured attempt and its bounded live authorization."""
        from polisyos.runtime.http.services.acquisition_surface_execution import (
            _resolve_world_bank_wdi_source_attempts,
        )
        from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
        from polisyos.runtime.quality.acquisition_executor import (
            _prepare_live_catalog_authorization,
        )
        from polisyos.runtime.quality.acquisition_route_loop import (
            VerifiedCandidateExperimentOrigin,
            _CandidateExperimentSourceIdentity,
        )
        from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
            resolve_current_candidate_unpriced_policy,
            verify_candidate_unpriced_experiment_policy_intent,
        )

        service = control_service
        if service is None and self._world_growth_bridge is not None:
            service = self._world_growth_bridge._source_control_service
        if (
            type(origin) is not VerifiedCandidateExperimentOrigin
            or type(service) is not ControlPlaneService
            or self._world_growth_bridge is None
        ):
            raise ValueError("candidate_experiment_source_owner_missing")
        policy_ref, policy = resolve_current_candidate_unpriced_policy(
            control_service=service, scope=origin.policy_scope
        )
        evidence = verify_candidate_unpriced_experiment_policy_intent(
            control_service=service,
            closure=_CandidateExperimentSourceIdentity(
                tenant_id=origin.tenant_id,
                cell_id=origin.cell_id,
                run_id=origin.run_id,
                source_job_id=origin.source_job_id,
                source_payload_ref=origin.source_payload_ref,
                capability_manifest_ref=origin.capability_manifest_ref,
            ),
            scope=origin.policy_scope,
            policy_ref=origin.policy_ref,
        )
        template = policy.configured_template
        if (
            policy_ref != origin.policy_ref
            or template is None
            or policy.source_payload_ref != origin.source_payload_ref
            or policy.request_content_hash != origin.request_content_hash
            or evidence.run_budget_usd != policy.original_metered_budget_usd
        ):
            raise ValueError("candidate_experiment_source_policy_changed")
        variable_id, entry_id, constraints, attempts = _resolve_world_bank_wdi_source_attempts(
            source=origin,
            authority=self._authority,
            registry=self._registry,
            provision=self._provision,
            provision_content_sha256=self._provision_content_sha256,
            artifact_store=self._artifact_store,
        )
        selected_authorization = policy.select_source_authorization(origin.source_attempt_prefix)
        matching = tuple(
            (attempt, receipt)
            for attempt, receipt in attempts
            if attempt.attempt_id == selected_authorization.attempt_id
        )
        if len(matching) != 1 or variable_id != selection.canonical_variable_id:
            raise ValueError("candidate_experiment_source_attempt_not_unique")
        attempt, harness = matching[0]
        bounded = LiveCatalogExecutionConstraints.model_validate(
            {
                **constraints.model_dump(),
                "max_response_bytes": min(
                    constraints.max_response_bytes, template.max_http_response_bytes
                ),
                "max_decompressed_bytes": min(
                    constraints.max_decompressed_bytes, template.max_http_decompressed_bytes
                ),
                "timeout_cap_seconds": min(
                    constraints.timeout_cap_seconds, template.max_http_timeout_seconds
                ),
            }
        )
        prepared = _prepare_live_catalog_authorization(
            authority=self._authority,
            entry_id=entry_id,
            attempt_id=attempt.attempt_id,
            constraints=bounded,
            registry_providers=service._registry_providers,
        )
        if prepared.authorization != selected_authorization:
            raise ValueError("candidate_experiment_live_authorization_changed")
        payload = {
            "schema_version": WORLD_BANK_WDI_ROUTE_BINDING_SCHEMA_VERSION,
            "tenant_id": origin.tenant_id,
            "cell_id": origin.cell_id,
            "run_id": origin.run_id,
            "route_id": origin.route_id,
            "target_variable": variable_id,
            "authority_entry_id": entry_id,
            "authority_provision_id": self._provision.provision_id,
            "authority_provision_content_sha256": self._provision_content_sha256,
            "authority_registry_content_sha256": self._registry.content_sha256,
            "connector_id": WORLD_BANK_WDI_CONNECTOR_ID,
            "attempt_id": attempt.attempt_id,
            "harness_receipt_content_sha256": harness.receipt_content_sha256,
            "carrier_receipt_sha256": harness.carrier_receipt_sha256,
            "constraints": bounded.model_dump(mode="json"),
        }
        binding = WorldBankWDIRouteExecutionBinding(
            **payload,
            binding_id="acquisition-route-binding:" + fabric_data_plane.content_sha256(payload),
        )
        resolved = self._authority.resolve(entry_id)
        if (
            binding.route_id != selection.route_id
            or binding.target_variable != selection.target_slot_id
            or binding.constraints.country_code != selection.country_code
            or binding.constraints.start_year != selection.year
            or binding.constraints.end_year != selection.year
            or resolved.entry.entry_id != entry_id
        ):
            raise ValueError("candidate_experiment_route_binding_mismatch")
        return binding, prepared

    def _current_candidate_experiment_authorization(
        self,
        *,
        service: ControlPlaneService,
        origin: VerifiedCandidateExperimentOrigin,
        binding: WorldBankWDIRouteExecutionBinding,
    ) -> fabric_data_plane.LiveExecutionAuthorization:
        from polisyos.runtime.quality.acquisition_executor import (
            _prepare_live_catalog_authorization,
        )

        return _prepare_live_catalog_authorization(
            authority=self._authority,
            entry_id=binding.authority_entry_id,
            attempt_id=binding.attempt_id,
            constraints=binding.constraints,
            registry_providers=service._registry_providers,
        ).authorization

    @staticmethod
    def _candidate_result(
        candidate_ref: ArtifactRef,
        owner_receipt_refs: tuple[str, ...],
        *,
        action_phase_ref: str,
    ) -> AcquisitionOwnerExecutionResult:
        """Return the selected candidate input without claiming observation growth."""
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionOwnerExecutionResult,
        )

        refs = tuple(
            dict.fromkeys((*owner_receipt_refs, str(candidate_ref.artifact_id), action_phase_ref))
        )
        return AcquisitionOwnerExecutionResult(
            schema_version="AcquisitionOwnerExecutionResult@1.1",
            disposition="candidate_input_prepared",
            owner_receipt_refs=refs,
            admitted_observation_delta=0,
            authority_badge="candidate_input_only",
            action_phase_ref=action_phase_ref,
            candidate_action_ref=candidate_ref,
        )

    def _admission_result(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        owner_receipt_refs: tuple[str, ...],
        growth: AcquisitionWorldGrowthReceipt | PersistedSemanticEpochProductionReceipt | None,
        *,
        action_phase_ref: str | None = None,
    ) -> AcquisitionOwnerExecutionResult:
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionOwnerExecutionResult,
        )
        from polisyos.runtime.quality.semantic_epoch import (
            PersistedSemanticEpochProductionReceipt,
        )

        if isinstance(growth, PersistedSemanticEpochProductionReceipt):
            if action_phase_ref is not None:
                bridge = self._world_growth_bridge
                if bridge is None:
                    self._raise_reentry_not_admitted()
                owner_receipt_refs = (
                    *owner_receipt_refs,
                    *bridge.deferred_admission_owner_refs(
                        closure, negative=growth, action_phase_ref=action_phase_ref
                    ),
                )
            else:
                owner_receipt_refs = (*owner_receipt_refs, str(growth.receipt_ref.artifact_id))
            growth = None
        if growth is not None:
            bridge = self._world_growth_bridge
            if bridge is None:
                self._raise_reentry_not_admitted()
            growth_ref = bridge.persist_growth(closure, growth)
            scoped_refs = (*owner_receipt_refs, growth_ref)
            if action_phase_ref is not None:
                scoped_refs = (*scoped_refs, action_phase_ref)
            return AcquisitionOwnerExecutionResult(
                disposition="world_committed",
                owner_receipt_refs=tuple(dict.fromkeys(scoped_refs)),
                admitted_observation_delta=growth.admitted_observation_delta,
                overlay_admission_receipt_ref=str(
                    growth.activation.overlay_admission_receipt_ref.artifact_id
                ),
                post_epoch_event_ref=str(
                    growth.activation.semantic_epoch_production_receipt_ref.artifact_id
                ),
                authority_badge="native_owner_verified",
                action_phase_ref=action_phase_ref,
            )
        if action_phase_ref is not None:
            owner_receipt_refs = tuple(dict.fromkeys((*owner_receipt_refs, action_phase_ref)))
        return AcquisitionOwnerExecutionResult(
            disposition="quarantined_no_growth",
            owner_receipt_refs=owner_receipt_refs,
            admitted_observation_delta=0,
            action_phase_ref=action_phase_ref,
        )

    def recover_owned_result(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        *,
        action_phase_ref: str | None = None,
    ) -> AcquisitionOwnerExecutionResult:
        """Recover only already-active native evidence; never retry a live effect."""
        bridge = self._world_growth_bridge
        if bridge is None:
            self._raise_reentry_not_admitted()
        if action_phase_ref is None:
            self._raise_reentry_not_admitted()
        candidate = bridge.recover_candidate_action(closure, action_phase_ref)
        if candidate is not None:
            candidate_ref, _receipt = candidate
            return self._candidate_result(candidate_ref, (), action_phase_ref=action_phase_ref)
        recovered = bridge.recover_admission(closure, action_phase_ref)
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionOwnerExecutionResult,
        )

        if recovered.disposition == "quarantined_no_growth":
            return AcquisitionOwnerExecutionResult(
                disposition="quarantined_no_growth",
                owner_receipt_refs=recovered.owner_receipt_refs,
                admitted_observation_delta=0,
                action_phase_ref=recovered.action_phase_ref,
            )
        growth = recovered.growth
        return AcquisitionOwnerExecutionResult(
            disposition="world_committed",
            owner_receipt_refs=recovered.owner_receipt_refs,
            admitted_observation_delta=growth.admitted_observation_delta,
            overlay_admission_receipt_ref=str(
                growth.activation.overlay_admission_receipt_ref.artifact_id
            ),
            post_epoch_event_ref=str(
                growth.activation.semantic_epoch_production_receipt_ref.artifact_id
            ),
            authority_badge="native_owner_verified",
            action_phase_ref=recovered.action_phase_ref,
        )

    def project_world_growth(
        self, closure: VerifiedAcquisitionRouteClosure
    ) -> AcquisitionWorldGrowthReceipt | None:
        """Reverify native admission for existing execution and re-entry flows."""
        bridge = self._world_growth_bridge
        return None if bridge is None else bridge.project_growth(closure)

    def project_world_growth_outcome(
        self, closure: VerifiedAcquisitionRouteClosure
    ) -> tuple[
        Literal["not_established", "no_growth", "admitted_delta"],
        AcquisitionWorldGrowthReceipt | None,
    ]:
        """Project only a selected, reverified current growth outcome."""
        bridge = self._world_growth_bridge
        return (
            ("not_established", None) if bridge is None else bridge.project_growth_outcome(closure)
        )

    def project_measurement_outcome(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        growth: AcquisitionWorldGrowthReceipt,
    ) -> MeasurementAcquisitionOutcome | None:
        """Expose the existing bridge's recomputed post-acquisition recommendation."""
        bridge = self._world_growth_bridge
        return None if bridge is None else bridge.project_measurement_outcome(closure, growth)

    def complete_positive_admission(
        self,
        closure: VerifiedAcquisitionRouteClosure,
    ) -> AcquisitionActionHeadRecord | None:
        """Dispatch real source admission through the shared evaluation owner."""
        if self._world_growth_bridge is None:
            return None
        if closure.native_derivation_leaf_scope is not None:
            # The source action has completed, while its declared model-input
            # goal may still need other leaves. The native collection owner
            # determines that state before any derived batch or N5; the scalar
            # evaluation-retention path cannot decide this different basis.
            return None
        from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
            complete_positive_acquisition_admission,
        )

        return complete_positive_acquisition_admission(self._world_growth_bridge, closure)

    def complete_candidate_reentry(
        self,
        closure: VerifiedAcquisitionRouteClosure,
    ) -> AcquisitionActionHeadRecord | None:
        """Resume candidate-only re-entry through the same live route owner."""
        if self._world_growth_bridge is None:
            return None
        consumer = getattr(self._world_growth_bridge, "complete_candidate_reentry", None)
        if not callable(consumer):
            return None
        return consumer(closure)

    def reenter(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        result: AcquisitionOwnerExecutionResult,
    ) -> str | NativeDerivationInputsPending:
        """Re-enter only after current native admission revalidation."""

        if (
            result.disposition != "world_committed"
            or self._world_growth_bridge is None
            or self._world_growth_bridge.selection(closure) is None
        ):
            self._raise_reentry_not_admitted()
        return self._world_growth_bridge.resume(closure, result.owner_receipt_refs)

    def resume_reentry(
        self,
        closure: VerifiedAcquisitionRouteClosure,
        owner_receipt_refs: tuple[str, ...],
    ) -> str | NativeDerivationInputsPending:
        """Recover re-entry from verified active owner receipts without refetching."""

        if (
            self._world_growth_bridge is None
            or self._world_growth_bridge.selection(closure) is None
        ):
            self._raise_reentry_not_admitted()
        return self._world_growth_bridge.resume(closure, owner_receipt_refs)

    def _prepare_paid_attempt_lease(
        self, binding: WorldBankWDIRouteExecutionBinding
    ) -> _PaidLiveAttemptLease:
        from polisyos.runtime.quality.acquisition_executor import (
            _prepare_live_catalog_authorization,
        )

        prepared = _prepare_live_catalog_authorization(
            authority=self._authority,
            entry_id=binding.authority_entry_id,
            attempt_id=binding.attempt_id,
            constraints=binding.constraints,
        )
        resolved = prepared.resolved
        authorization = prepared.authorization
        if (
            resolved.entry.entry_id != binding.authority_entry_id
            or resolved.authority_provision_id != binding.authority_provision_id
            or resolved.authority_provision_content_sha256
            != binding.authority_provision_content_sha256
            or resolved.registry_content_sha256 != binding.authority_registry_content_sha256
            or prepared.harness_receipt_content_sha256 != binding.harness_receipt_content_sha256
            or authorization.attempt_id != binding.attempt_id
            or authorization.connector_id != binding.connector_id
            or authorization.harness.carrier_receipt_sha256 != binding.carrier_receipt_sha256
        ):
            raise LiveAcquisitionExecutionError("live_route_lease_authorization_drift")
        payload = {
            "schema_version": _PAID_LIVE_ATTEMPT_LEASE_SCHEMA_VERSION,
            "binding_id": binding.binding_id,
            "authority_entry_id": binding.authority_entry_id,
            "authority_provision_content_sha256": binding.authority_provision_content_sha256,
            "authorization": authorization.model_dump(mode="json"),
        }
        return _PaidLiveAttemptLease.model_validate(
            {**payload, "content_sha256": fabric_data_plane.content_sha256(payload)}
        )

    def _require_current_measurement_offer(self, closure: VerifiedAcquisitionRouteClosure) -> None:
        """Recheck adopted award, useful window and source before fresh connector I/O."""
        from datetime import UTC, datetime

        from polisyos.runtime.quality.acquisition_planner import verify_ordinary_acquisition_offers

        offer = closure.ordinary_offer
        if offer is None or offer.measurement_handoff is None:
            return
        if offer.measurement_handoff.observation_rule is None:
            raise LiveAcquisitionExecutionError("measurement_acquisition_signal_rule_not_adopted")
        bridge = self._world_growth_bridge
        if bridge is None or offer not in bridge.config.ordinary_offers:
            raise LiveAcquisitionExecutionError("measurement_acquisition_offer_not_adopted")
        verify_ordinary_acquisition_offers(
            self._artifact_store,
            authority=self._authority,
            scope=offer.scope,
            planner_report=closure.planner_report,
            cost_basis=closure.cost_basis_record,
            constraints=_constraints_from_live_variable_route(closure),
            offers=(offer,),
            now=datetime.now(UTC),
        )

    def _reserve_first_fresh(
        self,
        bindings: tuple[WorldBankWDIRouteExecutionBinding, ...],
        *,
        closure: VerifiedAcquisitionRouteClosure | None = None,
    ) -> WorldBankWDIRouteExecutionBinding:
        binding, _ = self._reserve_first_route_attempt(bindings, closure=closure, paid=False)
        return binding

    def _reserve_first_route_attempt(
        self,
        bindings: tuple[WorldBankWDIRouteExecutionBinding, ...],
        *,
        closure: VerifiedAcquisitionRouteClosure | None,
        paid: bool,
    ) -> tuple[WorldBankWDIRouteExecutionBinding, _PaidLiveAttemptLease | None]:
        lease_root = self._runtime_state_root / _RUNTIME_SUBTREE / "attempt-leases"
        lease_root.mkdir(parents=True, exist_ok=True)
        for binding in bindings:
            if paid and self._execution_claim_path(binding).exists():
                continue
            lease_path = self._lease_path(binding)
            paid_lease = self._prepare_paid_attempt_lease(binding) if paid else None
            lease = (
                paid_lease if paid_lease is not None else _WorldBankWDIAttemptLease(binding=binding)
            )
            encoded = (
                canon.to_canonical_bytes(
                    lease.model_dump(mode="json"),
                    canon.CanonSpec(forbid_floats=False),
                )
                + b"\n"
            )
            if closure is not None:
                self._require_native_quote_or_paid_attempt(closure, allow_paid=False)
            try:
                descriptor = os.open(
                    lease_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o400,
                )
            except FileExistsError:
                if self._reserved_binding_is_reusable(binding, paid_lease=paid_lease):
                    return binding, paid_lease
                continue
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                _fsync_directory(lease_root)
            except BaseException:
                # A partial or malformed lease remains consumed. Reuse would convert an
                # uncertain persistence outcome into replay authority.
                raise
            return binding, paid_lease
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionServiceError,
        )

        raise AcquisitionActionServiceError("acquisition_live_attempt_exhausted")

    def _reserved_binding_is_reusable(
        self,
        binding: WorldBankWDIRouteExecutionBinding,
        *,
        paid_lease: _PaidLiveAttemptLease | None = None,
    ) -> bool:
        if self._execution_claim_path(binding).exists():
            return False
        try:
            lease = _ATTEMPT_LEASE_ADAPTER.validate_python(
                canon.from_canonical_bytes(self._lease_path(binding).read_bytes())
            )
        except (OSError, ValueError):
            return False
        if isinstance(lease, _WorldBankWDIAttemptLease):
            return lease.binding == binding
        return paid_lease is not None and lease == paid_lease

    def _require_candidate_experiment_attempt_available(
        self,
        binding: WorldBankWDIRouteExecutionBinding,
    ) -> None:
        """Fail before budget setup when the exact candidate attempt is already consumed."""
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionServiceError,
        )

        lease_path = self._lease_path(binding)
        claim_path = self._execution_claim_path(binding)
        try:
            claim_path.lstat()
        except FileNotFoundError:
            pass
        else:
            raise AcquisitionActionServiceError("acquisition_live_attempt_exhausted")

        try:
            lease_path.lstat()
        except FileNotFoundError:
            return
        if not self._reserved_binding_is_reusable(binding):
            raise AcquisitionActionServiceError("acquisition_live_attempt_exhausted")

    def _claim_reserved_binding(
        self,
        binding: WorldBankWDIRouteExecutionBinding,
    ) -> None:
        claim_path = self._execution_claim_path(binding)
        payload = {
            "schema_version": "polisyos.runtime.world_bank_wdi_attempt_claim.v1",
            "binding_id": binding.binding_id,
        }
        encoded = canon.to_canonical_bytes(payload) + b"\n"
        try:
            descriptor = os.open(
                claim_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o400,
            )
        except FileExistsError as exc:
            from polisyos.runtime.http.services.acquisition_action_service import (
                AcquisitionActionServiceError,
            )

            raise AcquisitionActionServiceError("acquisition_live_attempt_exhausted") from exc
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        _fsync_directory(claim_path.parent)

    def _lease_path(self, binding: WorldBankWDIRouteExecutionBinding) -> Path:
        token = hashlib.sha256(
            b"polisyos.world-bank-wdi-attempt-lease.v1\0" + binding.attempt_id.encode("utf-8")
        ).hexdigest()
        return self._runtime_state_root / _RUNTIME_SUBTREE / "attempt-leases" / f"{token}.json"

    def _execution_claim_path(self, binding: WorldBankWDIRouteExecutionBinding) -> Path:
        return self._lease_path(binding).with_suffix(".claim")

    def _runtime_artifact_store_root(self) -> Path:
        """Resolve the connector-cache root from the exact runtime artifact store."""

        store_root = getattr(self._artifact_store, "root", None)
        if store_root is None:
            raise LiveAcquisitionExecutionError("live_artifact_store_backing_mismatch")
        return Path(store_root).resolve()

    def _governed_journal_path(
        self,
        binding: WorldBankWDIRouteExecutionBinding,
    ) -> Path:
        token = _route_scope_token(binding)
        route_root = self._runtime_state_root / _RUNTIME_SUBTREE / "routes" / token
        route_root.mkdir(parents=True, exist_ok=True)
        return route_root / "evidence-journal.jsonl"

    @staticmethod
    def _raise_attempt_exhausted() -> NoReturn:
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionServiceError,
        )

        raise AcquisitionActionServiceError("acquisition_live_attempt_exhausted")

    @staticmethod
    def _raise_reentry_not_admitted() -> NoReturn:
        from polisyos.runtime.http.services.acquisition_action_service import (
            AcquisitionActionServiceError,
        )

        raise AcquisitionActionServiceError("acquisition_live_evidence_not_admitted")


def build_production_world_bank_wdi_execution_port(
    *,
    control_service: ControlPlaneService,
    world_growth_config: AcquisitionWorldGrowthConfig | None = None,
    epoch_deployment: EpochDeployment | None = None,
) -> WorldBankWDIAcquisitionExecutionPort | None:
    """Build the canonical port only for a production deployment with all owner files."""

    policy_resolver = getattr(control_service, "_policy_resolver", None)
    if getattr(policy_resolver, "default_profile", None) != "production":
        return None
    repo_root = Path(__file__).resolve().parents[5]
    catalog_api: Any = data_forge_read_api.catalog
    provision_path = repo_root / Path(str(catalog_api.DEFAULT_ACQUISITION_AUTHORITY_PROVISION))
    if not provision_path.is_file():
        return None
    provision_raw = provision_path.read_bytes()
    provision = cast(
        "_AcquisitionAuthorityProvision",
        catalog_api.AcquisitionAuthorityProvision.model_validate_json(provision_raw),
    )
    baseline_path = _repo_owner_path(repo_root, provision.baseline_owner_ref)
    l5_path = _repo_owner_path(repo_root, provision.l5_measurement_registry_owner_ref)
    if baseline_path is None or l5_path is None:
        return None
    if not baseline_path.is_file() or not l5_path.is_file():
        return None
    authority = cast(
        "_CanonicalAcquisitionAuthority",
        catalog_api.CanonicalAcquisitionAuthority.from_provision(
            repo_root=repo_root,
            baseline_path=baseline_path,
            l5_measurement_registry_path=l5_path,
        ),
    )
    registry_path = Path(authority.registry_path)
    if not registry_path.is_file():
        return None
    registry = cast(
        "_AcquisitionAuthorityRegistry",
        catalog_api.AcquisitionAuthorityRegistry.model_validate_json(registry_path.read_bytes()),
    )
    world_growth_bridge = None
    if world_growth_config is not None:
        from polisyos.runtime.quality.acquisition_world_growth import AcquisitionWorldGrowthBridge

        world_growth_bridge = AcquisitionWorldGrowthBridge(
            config=world_growth_config,
            repo_root=repo_root,
            runtime_root=Path(control_service._cas_root),
            authority=authority,
            artifact_store=control_service._artifact_store,
            event_log=control_service._diagnostic_event_log,
            epoch_deployment=epoch_deployment,
            promotion_runtime=control_service._promotion_runtime,
            cycle_substrate_context_admission_owner=(
                control_service._cycle_substrate_context_admission_owner
            ),
            control_store=control_service._control_store,
            action_head_sink=control_service.acquisition_route_sink,
            source_control_service=control_service,
        )
    return WorldBankWDIAcquisitionExecutionPort(
        world_growth_bridge=world_growth_bridge,
        authority=authority,
        registry=registry,
        provision=provision,
        provision_content_sha256="sha256:" + hashlib.sha256(provision_raw).hexdigest(),
        runtime_state_root=Path(control_service._cas_root),
        artifact_store=control_service._artifact_store,
    )


def _repo_owner_path(repo_root: Path, owner_ref: str) -> Path | None:
    if not owner_ref.startswith("repo://"):
        return None
    relative = Path(owner_ref.removeprefix("repo://"))
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        return None
    candidate = (repo_root / relative).resolve()
    try:
        candidate.relative_to(repo_root)
    except ValueError:
        return None
    return candidate


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = [
    "WORLD_BANK_WDI_CONNECTOR_ID",
    "WORLD_BANK_WDI_ROUTE_BINDING_SCHEMA_VERSION",
    "WorldBankWDIAcquisitionExecutionPort",
    "WorldBankWDIRouteExecutionBinding",
    "build_production_world_bank_wdi_execution_port",
    "resolve_world_bank_wdi_route_execution_bindings",
]
