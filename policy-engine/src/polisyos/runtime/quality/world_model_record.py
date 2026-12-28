"""Versioned world-model bridge over Fabric, Data Forge, IR, Foundry, and SKG.

This module owns only the lifecycle envelope. It does not store facts, own
runtime state, execute mechanisms, or replace SKG priors; it binds existing
substrates into one content-addressed world version that downstream simulation
and value steps can name and resolve.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
)

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    ArtifactStore,
    CoreJSONArtifactStore,
    InputRef,
    PutOptions,
    SchemaInfo,
    artifact_ref_for_manifest,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    matches_artifact_store_protocol,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import (
    ExecPlanRef,
    ExecuteRequest,
    FoundryInputBindingReportRef,
    FoundryInputBindings,
    FoundryInputBindingsRef,
)
from polisyos.pdc import (
    WORLD_MODEL_RECORD_ARTIFACT_KIND,
    WORLD_MODEL_RECORD_SCHEMA_NAME,
    WORLD_MODEL_RECORD_SCHEMA_V2_VERSION,
    WORLD_MODEL_RECORD_SCHEMA_VERSION,
    BranchMode,
    DataForgeBindingRef,
    DeploymentUpdateRefs,
    FabricWorldRef,
    FoundryBindingRef,
    PolicySlotBinding,
    ResolvedSubstrateEntryRef,
    SimulationModelRef,
    SkgCausalPriorRef,
    SubstrateRegistryRef,
    WorldModelArtifactViews,
    WorldModelLimitations,
    WorldModelRecord,
    gy_content_hash,
    serialize_world_model_record_for_storage,
    world_model_record_content_hash_from_fields,
)
from polisyos.pdc import (
    SubstrateLayer as _SubstrateLayer,
)
from polisyos.pdc import (
    world_model_record_content_hash as _world_model_record_content_hash,
)
from polisyos.runtime.quality.substrate_registry import (
    SUBSTRATE_REGISTRY_ARTIFACT_KIND,
    SubstrateRegistry,
    SubstrateRegistryEntry,
    SubstrateRegistryError,
    load_substrate_registry,
)

if TYPE_CHECKING:
    from polisyos.core.contracts import (
        DataSnapshot,
        FoundryInputBindingRule,
        ModelStateResourceLimits,
        ResolvedInputBindingManifestRef,
        StateSnapshotRef,
    )
    from polisyos.core.derivations import CompositionResolution
    from polisyos.foundry import BoundModelState
    from polisyos.foundry.data_plane import InputBindingsBuildResult
    from polisyos.ir import ModelSpec
    from polisyos.ir.kernel import SlotRegistry
    from polisyos.runtime.quality.intervention_atom_binding import InterventionAtomBinding

_DATA_FORGE_SNAPSHOT_BINDING_SCHEMA_VERSION = "policyos.runtime.data_forge_snapshot_binding.v1"

# Compatibility exports preserve the historical Runtime module surface while
# PDC owns the exact objects.
SubstrateLayer = _SubstrateLayer
world_model_record_content_hash = _world_model_record_content_hash


class WorldModelRecordError(ValueError):
    """Fail-closed error raised when world substrates cannot form one version."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(f"{code}: {message or code}")


def derive_candidate_scenario_world_model_record(
    base_record: WorldModelRecord,
    *,
    ncm_artifact_ref: ArtifactRef,
    declaration_content_hash: str,
    substrate_registry_view_ref: ArtifactRef | None = None,
    scenario_fabric_ref: FabricWorldRef | None = None,
) -> WorldModelRecord:
    """Derive one limited WMR that names a declared candidate NCM view.

    This pure projection preserves the supplied WMR's underlying substrates.
    A separately governed scenario may supply its exact Fabric selection.
    It does not write the world, acquire data, or grant empirical authority.
    The selected view is the full owner-issued CAS reference, including its
    manifest profile selector; the domain-level NCM IDs remain a projection.
    """
    if type(base_record) is not WorldModelRecord:
        raise WorldModelRecordError("candidate_scenario_base_wmr_untyped")
    if base_record.authority_status != "limited":
        raise WorldModelRecordError("candidate_scenario_wmr_basis_not_limited")
    if not isinstance(ncm_artifact_ref, ArtifactRef):
        raise WorldModelRecordError("candidate_scenario_ncm_view_invalid")

    try:
        selected_ncm_ref = ArtifactRef(**ncm_artifact_ref.model_dump(mode="python"))
        canonical_declaration_hash = str(ArtifactID(declaration_content_hash))
        if canonical_declaration_hash != declaration_content_hash:
            raise ValueError("candidate declaration hash is not canonical")
    except (TypeError, ValueError) as exc:
        raise WorldModelRecordError("candidate_scenario_ncm_view_invalid", str(exc)) from exc
    if selected_ncm_ref.kind != "ir.ncm_spec" or selected_ncm_ref.media_type != "application/json":
        raise WorldModelRecordError(
            "candidate_scenario_ncm_view_invalid",
            "expected an owner-issued JSON ir.ncm_spec ref",
        )

    try:
        for prior_id in base_record.simulation_model_ref.ncm_refs:
            if str(ArtifactID(prior_id)) != prior_id:
                raise ValueError("WMR basis NCM ref is not canonical")
    except (TypeError, ValueError) as exc:
        raise WorldModelRecordError(
            "candidate_scenario_wmr_basis_ncm_ref_not_cas", str(exc)
        ) from exc

    try:
        base_views = world_model_artifact_views(base_record)
    except (TypeError, ValueError) as exc:
        raise WorldModelRecordError("candidate_scenario_wmr_basis_views_invalid", str(exc)) from exc

    selected_registry_view: ArtifactRef | None = None
    if substrate_registry_view_ref is not None:
        try:
            selected_registry_view = ArtifactRef(
                **substrate_registry_view_ref.model_dump(mode="python")
            )
            ArtifactID.model_validate(str(selected_registry_view.artifact_id))
        except (AttributeError, TypeError, ValueError) as exc:
            raise WorldModelRecordError(
                "candidate_scenario_substrate_registry_view_invalid", str(exc)
            ) from exc
        if (
            selected_registry_view.kind != SUBSTRATE_REGISTRY_ARTIFACT_KIND
            or selected_registry_view.media_type != "application/json"
        ):
            raise WorldModelRecordError(
                "candidate_scenario_substrate_registry_view_invalid",
                "expected an owner-selected JSON substrate-registry ref",
            )
        existing_registry_view = base_views.substrate_registry_ref
        if existing_registry_view is not None and artifact_ref_identity_key(
            existing_registry_view
        ) != artifact_ref_identity_key(selected_registry_view):
            raise WorldModelRecordError("candidate_scenario_substrate_registry_view_conflict")

    selected_views: list[ArtifactRef] = []
    seen_view_identities: set[tuple[str, str, str, str | None]] = set()
    for ref in (*base_views.ncm_refs, selected_ncm_ref):
        identity = artifact_ref_identity_key(ref)
        if identity in seen_view_identities:
            continue
        selected_views.append(ref)
        seen_view_identities.add(identity)

    try:
        artifact_views = WorldModelArtifactViews.model_validate(
            {
                **base_views.model_dump(mode="python"),
                **(
                    {"substrate_registry_ref": selected_registry_view}
                    if selected_registry_view is not None
                    else {}
                ),
                "ncm_refs": tuple(selected_views),
            }
        )
    except (TypeError, ValueError) as exc:
        raise WorldModelRecordError("candidate_scenario_ncm_view_invalid", str(exc)) from exc

    model_ref = base_record.simulation_model_ref.model_copy(
        update={
            "ncm_refs": tuple(str(ref.artifact_id) for ref in selected_views),
            "assumptions": (
                *base_record.simulation_model_ref.assumptions,
                {
                    "assumption": "declared synthetic candidate model",
                    "declaration_content_hash": declaration_content_hash,
                    "status": "candidate_only_not_empirically_grounded",
                },
            ),
            "fidelity_level": "declared_candidate_scenario",
            "calibrated": False,
            "calibration_ref": None,
        }
    )
    registry_ref = base_record.substrate_registry_ref
    fabric_world_ref = base_record.fabric_world_ref
    branch_mode = base_record.branch_mode
    if scenario_fabric_ref is not None:
        original = fabric_world_ref
        if (
            scenario_fabric_ref.snapshot_root != original.snapshot_root
            or scenario_fabric_ref.branch == original.branch
            or scenario_fabric_ref.snapshot_id == original.snapshot_id
            or scenario_fabric_ref.as_of_tx_time is None
            or scenario_fabric_ref.as_of_valid_time != original.as_of_valid_time
            or scenario_fabric_ref.world_query_policy != original.world_query_policy
            or scenario_fabric_ref.content_query_digest != original.content_query_digest
            or scenario_fabric_ref.content_query_row_count != original.content_query_row_count
        ):
            raise WorldModelRecordError("candidate_scenario_fabric_scope_changed")
        fabric_world_ref = scenario_fabric_ref
        branch_mode = BranchMode.SCENARIO
    data_forge_binding_ref = base_record.data_forge_binding_ref
    if selected_registry_view is not None:
        previous_registry_locator = registry_ref.registry_artifact_ref
        selected_registry_id = str(selected_registry_view.artifact_id)
        registry_ref = registry_ref.model_copy(
            update={"registry_artifact_ref": selected_registry_id}
        )
        # The boundary producer can use the same legacy registry locator for
        # these provenance fields. Rebind only exact aliases; preserve unrelated
        # provenance references and never rewrite the supplied v1 record.
        if (
            previous_registry_locator is not None
            and fabric_world_ref.provenance_manifest_ref == previous_registry_locator
        ):
            fabric_world_ref = fabric_world_ref.model_copy(
                update={"provenance_manifest_ref": selected_registry_id}
            )
        if (
            previous_registry_locator is not None
            and data_forge_binding_ref.provenance_manifest_ref == previous_registry_locator
        ):
            data_forge_binding_ref = data_forge_binding_ref.model_copy(
                update={"provenance_manifest_ref": selected_registry_id}
            )
    draft = base_record.model_copy(
        update={
            "schema_version": WORLD_MODEL_RECORD_SCHEMA_V2_VERSION,
            "artifact_views": artifact_views,
            "producer_ref": (
                "polisyos.runtime.quality.world_model_record."
                "derive_candidate_scenario_world_model_record"
            ),
            "authority_status": "limited",
            "substrate_registry_ref": registry_ref,
            "fabric_world_ref": fabric_world_ref,
            "branch_mode": branch_mode,
            "created_at": (
                fabric_world_ref.as_of_tx_time if scenario_fabric_ref else base_record.created_at
            ),
            "tx_time_scope": (
                fabric_world_ref.as_of_tx_time if scenario_fabric_ref else base_record.tx_time_scope
            ),
            "data_forge_binding_ref": data_forge_binding_ref,
            "simulation_model_ref": model_ref,
            "world_model_record_id": "world_model_record_0000000000000000",
            "content_hash": "sha256:" + "0" * 64,
        }
    )
    content_hash = world_model_record_content_hash(draft)
    payload = draft.model_dump(mode="json")
    payload.update(
        {
            "world_model_record_id": (
                f"world_model_record_{content_hash.removeprefix('sha256:')[:16]}"
            ),
            "content_hash": content_hash,
        }
    )
    try:
        return WorldModelRecord.model_validate(payload)
    except (TypeError, ValueError) as exc:
        raise WorldModelRecordError("candidate_scenario_wmr_invalid", str(exc)) from exc


class _StrictModel(BaseModel):
    """Strict immutable base model for Runtime-owned consumer DTOs."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class WorldModelSimulationInput(_StrictModel):
    """Consumer DTO for running Foundry execution against a world record."""

    world_model_record_id: str
    world_model_record_content_hash: str
    schema_version: str
    branch_mode: BranchMode
    input_bindings_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    bound_state_snapshot_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    registry_bundle_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")

    def to_execute_request(self, *, exec_plan_ref: ExecPlanRef) -> ExecuteRequest:
        """Build a Foundry ``ExecuteRequest`` using this record's bound state."""

        return ExecuteRequest(
            exec_plan_ref=exec_plan_ref,
            input_bindings_ref=FoundryInputBindingsRef(artifact_id=self.input_bindings_ref),
            registry_bundle_ref=ArtifactRef(
                artifact_id=self.registry_bundle_ref,
                kind="core.registry_bundle",
                media_type="application/json",
            ),
            notes=[
                f"world_model_record_id:{self.world_model_record_id}",
                f"world_model_record_content_hash:{self.world_model_record_content_hash}",
            ],
        )


class ResolvedWorldModelAtomBinding(_StrictModel):
    """Resolved N2 atom hook with concrete world version and state paths."""

    world_model_record_id: str
    world_model_record_content_hash: str
    schema_version: str
    branch_mode: BranchMode
    target_slot_bindings: tuple[PolicySlotBinding, ...]
    input_bindings_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    bound_state_snapshot_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class WorldModelBuildResult:
    """Collect the record and real bound Foundry state emitted by the builder."""

    record: WorldModelRecord
    record_ref: ArtifactRef
    input_bindings_ref: FoundryInputBindingsRef
    input_binding_report_ref: ArtifactRef
    bound_state_snapshot_ref: StateSnapshotRef
    bound_global_state: object
    data_snapshot_ref: ArtifactRef


@dataclass(frozen=True, slots=True)
class VerifiedWorldModelCorrection:
    """Exact source selections proven for a downgrade-only decision review event."""

    previous_snapshot_ref: ArtifactRef
    corrected_snapshot_ref: ArtifactRef
    previous_certificate_ref: ArtifactRef
    corrected_certificate_ref: ArtifactRef
    slot_id: str
    previous_value: Decimal
    corrected_value: Decimal
    valid_at: datetime
    source_known_at: datetime
    retained_at: datetime


@dataclass(frozen=True)
class _ParsedSkgSnapshotRef:
    """Parsed local SKG snapshot locator resolved by the SKG owner."""

    db_path: Path
    version_id: int


@dataclass(frozen=True)
class _FabricWorldContentSignal:
    """Stable content signal from owner-resolved Fabric world query results."""

    digest: str
    row_count: int


class _FabricQueryFrame(Protocol):
    """Minimal DataFrame surface returned by Fabric world queries."""

    columns: Sequence[object]

    def to_dict(self, orient: str = "dict") -> object:
        """Return rows in a pandas-compatible dictionary orientation."""
        ...


def _reject_selected_manifest_views_for_wmr_v1(
    refs: Mapping[str, ArtifactRef | None],
) -> None:
    """Refuse selected CAS views before WMR v1 narrows typed refs to bare IDs."""

    selected = sorted(
        label
        for label, ref in refs.items()
        if ref is not None and ref.manifest_profile_sha256 is not None
    )
    if selected:
        raise WorldModelRecordError(
            "selected_manifest_view_not_expressible_by_wmr_v1",
            ", ".join(selected),
        )


def _view_ref_for_id(
    artifact_id: str,
    *,
    kind: str,
) -> ArtifactRef:
    """Construct the explicitly historical default-view ref for WMR v1."""

    return ArtifactRef(
        artifact_id=artifact_id,
        kind=kind,
        media_type="application/json",
    )


def world_model_artifact_views(record: WorldModelRecord) -> WorldModelArtifactViews:
    """Return revalidated selected views, reconstructing defaults only for v1."""

    validated = WorldModelRecord.model_validate(record.model_dump(mode="json"))
    if validated.schema_version == WORLD_MODEL_RECORD_SCHEMA_V2_VERSION:
        if validated.artifact_views is None:
            raise WorldModelRecordError("world_model_v2_artifact_views_missing")
        return validated.artifact_views
    if validated.schema_version != WORLD_MODEL_RECORD_SCHEMA_VERSION:
        raise WorldModelRecordError("world_model_record_schema_unsupported")
    world = validated
    simulation = world.simulation_model_ref
    foundry = world.foundry_binding_ref
    substrate_id = world.substrate_registry_ref.registry_artifact_ref
    return WorldModelArtifactViews(
        data_snapshot_ref=_view_ref_for_id(
            simulation.data_snapshot_ref,
            kind="fabric.data_snapshot",
        ),
        registry_bundle_ref=_view_ref_for_id(
            simulation.registry_bundle_ref,
            kind="core.registry_bundle",
        ),
        model_spec_ref=_view_ref_for_id(simulation.model_spec_ref, kind="ir.model_spec"),
        input_bindings_ref=_view_ref_for_id(
            foundry.input_bindings_ref,
            kind="foundry.input_bindings",
        ),
        bound_state_snapshot_ref=_view_ref_for_id(
            foundry.bound_state_snapshot_ref,
            kind="foundry.state_snapshot",
        ),
        input_binding_report_ref=_view_ref_for_id(
            foundry.mapping_rules_ref,
            kind="foundry.input_binding_report",
        ),
        substrate_registry_ref=(
            _view_ref_for_id(
                substrate_id,
                kind=SUBSTRATE_REGISTRY_ARTIFACT_KIND,
            )
            if substrate_id is not None and substrate_id.startswith("sha256:")
            else None
        ),
        program_graph_refs=tuple(
            _view_ref_for_id(value, kind="foundry.program_graph")
            for value in simulation.program_graph_refs
        ),
        ncm_refs=tuple(
            _view_ref_for_id(value, kind="ir.ncm_spec") for value in simulation.ncm_refs
        ),
    )


@dataclass(frozen=True)
class WorldModelOwnerValues:
    """Read-only resolved WMR inputs; selected input custody remains with the caller."""

    record: WorldModelRecord
    model_spec: ModelSpec
    registry_values: dict[str, object]
    substrate_registry: SubstrateRegistry
    data_forge_binding: DataForgeBindingRef
    resolved_fabric_world: FabricWorldRef
    policy_slot_map: tuple[PolicySlotBinding, ...]


def read_world_model_record_owner_values(
    store: ArtifactStore,
    *,
    world_model_record: WorldModelRecord,
    registry_bundle_ref: ArtifactRef,
    substrate_registry: SubstrateRegistry | None = None,
) -> WorldModelOwnerValues:
    """Reopen embedded world values through their actual owners without writing a world.

    A configured legacy base may supply its real typed substrate registry when
    no CAS registry view exists. A hash or locator alone cannot supply that value.
    """
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.registry import load_registry_bundle_content
    from polisyos.ir import ModelSpec

    if type(world_model_record) is not WorldModelRecord:
        raise WorldModelRecordError("world_semantic_record_untyped")
    checked = WorldModelRecord.model_validate(world_model_record.model_dump(mode="json"))
    # The calling source owner binds this embedded WMR to its actual selected
    # input. A separately persisted WMR artifact is not required by this producer.
    persisted = checked
    views = world_model_artifact_views(persisted)
    if artifact_ref_identity_key(views.registry_bundle_ref) != artifact_ref_identity_key(
        registry_bundle_ref
    ):
        raise WorldModelRecordError("world_semantic_registry_selection_mismatch")
    registry = load_registry_bundle_content(store, registry_bundle_ref)
    registry_values: dict[str, object] = {}
    for field in fields(registry):
        value = getattr(registry, field.name)
        if value is None:
            registry_values[field.name] = None
        elif isinstance(value, BaseModel):
            registry_values[field.name] = value.model_dump(mode="json")
        else:
            raise WorldModelRecordError("world_semantic_registry_field_not_established", field.name)
    selected_model = ModelSpec.model_validate(load_core_json_artifact(store, views.model_spec_ref))
    if (
        gy_content_hash(selected_model.model_dump(mode="json"))
        != persisted.simulation_model_ref.model_spec_hash
    ):
        raise WorldModelRecordError("world_semantic_model_hash_mismatch")
    if persisted.producer_ref == (
        "polisyos.runtime.quality.data_state_substrate.build_acquired_observation_candidate_world"
    ):
        simulation = persisted.simulation_model_ref
        expected_simulation = _prepare_world_simulation_model_ref(
            model_spec=selected_model,
            model_spec_ref=views.model_spec_ref,
            registry_bundle_ref=registry_bundle_ref,
            mechanism_refs=simulation.mechanism_refs,
            gcm_refs=simulation.gcm_refs,
            ncm_refs=simulation.ncm_refs,
            program_graph_refs=simulation.program_graph_refs,
        )
        if simulation != expected_simulation:
            raise WorldModelRecordError("world_semantic_simulation_ref_mismatch")
    selected_registry = substrate_registry
    if views.substrate_registry_ref is not None:
        selected_registry = load_substrate_registry(store, views.substrate_registry_ref)
        if substrate_registry is not None and selected_registry != substrate_registry:
            raise WorldModelRecordError("world_semantic_substrate_registry_mismatch")
    if selected_registry is None:
        raise WorldModelRecordError("world_semantic_substrate_values_not_established")
    resolved_substrate = _resolve_substrate_registry_ref(
        store,
        selected_registry,
        required_sources=(),
        required_families=(),
        registry_artifact_ref=views.substrate_registry_ref,
        loaded_registry=selected_registry,
    )
    if (
        resolved_substrate.content_hash != persisted.substrate_registry_ref.content_hash
        or resolved_substrate.substrate_version_id
        != persisted.substrate_registry_ref.substrate_version_id
    ):
        raise WorldModelRecordError("world_semantic_substrate_registry_mismatch")
    slots = _policy_slot_map(
        registry.slot_registry,
        policy_slot_ids=tuple(binding.slot_id for binding in persisted.policy_slot_map),
    )
    if slots != persisted.policy_slot_map:
        raise WorldModelRecordError("world_semantic_slot_map_mismatch")
    binding = _load_data_forge_binding_ref(
        persisted.data_forge_binding_ref.binding_path or "",
        role=persisted.data_forge_binding_ref.role,
    )
    if binding != persisted.data_forge_binding_ref:
        raise WorldModelRecordError("world_semantic_data_forge_binding_mismatch")
    fabric = _resolve_fabric_world_ref(persisted.fabric_world_ref)
    if fabric != persisted.fabric_world_ref:
        raise WorldModelRecordError("world_semantic_fabric_readback_mismatch")
    _resolve_skg_causal_prior_ref(persisted.skg_causal_prior_ref)
    return WorldModelOwnerValues(
        record=persisted,
        model_spec=selected_model,
        registry_values=registry_values,
        substrate_registry=selected_registry,
        data_forge_binding=binding,
        resolved_fabric_world=fabric,
        policy_slot_map=slots,
    )


def _prepare_world_simulation_model_ref(
    *,
    model_spec: ModelSpec,
    model_spec_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
    mechanism_refs: Sequence[str],
    gcm_refs: Sequence[str],
    ncm_refs: Sequence[str],
    program_graph_refs: Sequence[str],
) -> SimulationModelRef:
    """Use the exact builder constructor for all simulation-model reference fields."""
    return SimulationModelRef(
        model_spec_ref=str(model_spec_ref.artifact_id),
        model_spec_hash=gy_content_hash(model_spec.model_dump(mode="json")),
        model_id=model_spec.model_id,
        data_snapshot_ref=model_spec.data_snapshot_ref,
        registry_bundle_ref=str(registry_bundle_ref.artifact_id),
        mechanism_refs=tuple(mechanism_refs),
        gcm_refs=tuple(gcm_refs),
        ncm_refs=tuple(ncm_refs),
        program_graph_refs=tuple(program_graph_refs),
        assumptions=tuple(
            assumption.model_dump(mode="json") for assumption in model_spec.assumptions
        ),
        fidelity_level=str(model_spec.fidelity_level.value),
        calibration_ref=model_spec.calibration_ref,
        calibrated=model_spec.calibrated,
    )


def build_world_model_record(
    store: ArtifactStore,
    *,
    fabric_world_ref: FabricWorldRef,
    data_forge_snapshot_binding_path: str | Path,
    data_snapshot_ref: ArtifactRef,
    model_spec: ModelSpec,
    skg_causal_prior_ref: SkgCausalPriorRef,
    substrate_registry: SubstrateRegistry,
    region_or_jurisdiction: str,
    population_scope: str,
    policy_domain: str,
    valid_time_scope: str,
    tx_time_scope: str,
    resolution: str,
    branch_mode: BranchMode,
    policy_slot_ids: Sequence[str],
    producer_ref: str,
    model_agent_boolean_slot_ids: Sequence[str] = (),
    model_agent_boolean_state_seed_ref: ArtifactRef | None = None,
    model_scalar_state_slot_ids: Sequence[str] = (),
    model_scalar_state_initial_snapshot_ref: ArtifactRef | None = None,
    model_scalar_state_source_ref: ArtifactRef | None = None,
    limits: ModelStateResourceLimits | None = None,
    data_forge_role: str = "academic",
    required_substrate_sources: Sequence[str] = (),
    required_substrate_families: Sequence[str] = (),
    substrate_registry_artifact_ref: ArtifactRef | str | None = None,
    registry_bundle_artifact_ref: ArtifactRef | None = None,
    _loaded_substrate_registry: SubstrateRegistry | None = None,
    _selected_substrate_registry_ref: SubstrateRegistryRef | None = None,
    foundry_binding_rules: Sequence[FoundryInputBindingRule] | None = None,
    resolved_binding_manifest_ref: ResolvedInputBindingManifestRef | None = None,
    mechanism_refs: Sequence[str] = (),
    gcm_refs: Sequence[str] = (),
    ncm_refs: Sequence[str] = (),
    program_graph_refs: Sequence[str] = (),
    program_graph_view_refs: Sequence[ArtifactRef] | None = None,
    ncm_view_refs: Sequence[ArtifactRef] | None = None,
    limitations: WorldModelLimitations | None = None,
    candidate_only: bool = False,
    deployment_update_refs: DeploymentUpdateRefs | None = None,
    return_selected_profile: bool = False,
    select_foundry_input_profiles: bool = False,
) -> WorldModelBuildResult:
    """Build and persist one versioned world record from existing substrates.

    Args:
        store: CAS store containing the Fabric ``DataSnapshot`` and receiving
            the Foundry bindings plus record artifact.
        fabric_world_ref: Fabric world snapshot/branch/as-of reference.
        data_forge_snapshot_binding_path: Path to the Data Forge binding file
            emitted by ``data_forge.kernel.snapshot``.
        data_snapshot_ref: CAS ref to the Fabric ``DataSnapshot`` consumed by
            Foundry.
        model_spec: Existing IR simulation contract for this world.
        skg_causal_prior_ref: SKG/G2 prior and transport trace reference.
        substrate_registry: S0 production-data substrate registry this world
            version resolves against.
        region_or_jurisdiction: Jurisdiction this world version represents.
        population_scope: Population this world version represents.
        policy_domain: Policy domain of the world version.
        valid_time_scope: Valid-time scope carried into bitemporal consumers.
        tx_time_scope: Transaction-time scope carried into audit consumers.
        resolution: World-model resolution, such as ``firm_month``.
        branch_mode: Observed/scenario/deployment-update branch semantics.
        policy_slot_ids: Slots that candidate atoms may target in this world.
        producer_ref: Producer reference for the lifecycle bridge.
        model_agent_boolean_slot_ids: Explicitly registered candidate Boolean
            stock slots selected for per-agent model-state storage.
        model_agent_boolean_state_seed_ref: Optional source-bound candidate
            seed for those slots. Its row positions refer only to the exact
            selected Foundry state snapshot and do not establish real-world
            event equivalence.
        model_scalar_state_slot_ids: Explicit registered global scalar slots carried by
            ``model_scalar_state_initial_snapshot_ref``.
        model_scalar_state_initial_snapshot_ref: Selected Foundry snapshot containing the
            exact initial state and real registered scalar layout. The snapshot must name
            this WMR's Foundry base snapshot and the selected source artifact.
        model_scalar_state_source_ref: Selected source artifact bound to the same data
            snapshot and registry bundle as the candidate scalar state.
        limits: Environment-owner-selected finite model-state capacity profile.
        data_forge_role: Binding row role to select from the Data Forge report.
        required_substrate_sources: Source ids that must resolve in S0.
        required_substrate_families: Family ids that must resolve in S0.
        substrate_registry_artifact_ref: Optional CAS ref to the persisted S0
            registry artifact.
        registry_bundle_artifact_ref: Optional exact registry bundle view;
            selected manifest metadata is retained in WMRv2.
        _loaded_substrate_registry: Internal S1 handoff that avoids rereading
            a registry already loaded and validated from this CAS.
        _selected_substrate_registry_ref: Internal exact projection to preserve
            from an existing WMR while continuing its world lineage.
        foundry_binding_rules: Optional explicit Foundry input binding rules.
        resolved_binding_manifest_ref: Optional exact candidate semantic selection
            for the existing snapshot; replayed by the Foundry binding owner.
        mechanism_refs: Existing mechanism refs to name; mechanisms remain
            owned by Foundry/IR registries.
        gcm_refs: Existing GCM refs to name.
        ncm_refs: Existing NCM refs to name.
        program_graph_refs: Existing program graph refs to name.
        program_graph_view_refs: Exact typed CAS views paired in order with
            ``program_graph_refs``; supplying them selects WMRv2.
        ncm_view_refs: Exact typed CAS views paired in order with ``ncm_refs``;
            supplying them selects WMRv2.
        limitations: Explicit limitation record, if already known.
        candidate_only: Mark this bound substrate as candidate-band only. The
            status is ``limited`` and requires at least one typed
            ``admissibility_blocker``; this does not confer authority.
        deployment_update_refs: Phase-6 forward hooks, not write-back logic.
        return_selected_profile: Return the exact writer-selected WMR manifest
            view. The default retains the historical profileless return.
        select_foundry_input_profiles: Persist the exact writer-selected
            Foundry input bindings, state snapshot, and input-binding report
            views in the WMR. The default preserves historical selection
            behavior for ordinary worlds without a model-input port.

    Raises:
        WorldModelRecordError: If any required substrate is missing or versions
            do not content-correspond.

    Returns:
        ``WorldModelBuildResult`` containing the persisted record and the real
        bound ``GlobalState`` emitted by Foundry input bindings.
    """

    if type(return_selected_profile) is not bool:
        raise TypeError("world_model_record_selected_profile_request_untyped")
    if type(select_foundry_input_profiles) is not bool:
        raise TypeError("world_model_foundry_input_profiles_request_untyped")
    requested_boolean_slot_ids = tuple(model_agent_boolean_slot_ids)
    if any(type(item) is not str or not item for item in requested_boolean_slot_ids):
        raise WorldModelRecordError("model_agent_boolean_slot_selection_invalid")
    if len(set(requested_boolean_slot_ids)) != len(requested_boolean_slot_ids):
        raise WorldModelRecordError("model_agent_boolean_slot_selection_duplicate")
    registered_boolean_slot_ids = tuple(sorted(requested_boolean_slot_ids))
    if not set(registered_boolean_slot_ids) <= {str(item) for item in policy_slot_ids}:
        raise WorldModelRecordError("model_agent_boolean_slot_not_in_policy_slot_map")
    if model_agent_boolean_state_seed_ref is not None and (
        not registered_boolean_slot_ids or not candidate_only
    ):
        raise WorldModelRecordError("model_agent_boolean_seed_requires_candidate_selected_slots")
    requested_scalar_slot_ids = tuple(model_scalar_state_slot_ids)
    if any(type(item) is not str or not item for item in requested_scalar_slot_ids):
        raise WorldModelRecordError("model_scalar_state_slot_selection_invalid")
    if len(set(requested_scalar_slot_ids)) != len(requested_scalar_slot_ids):
        raise WorldModelRecordError("model_scalar_state_slot_selection_duplicate")
    registered_scalar_slot_ids = tuple(sorted(requested_scalar_slot_ids))
    if set(registered_scalar_slot_ids) & set(registered_boolean_slot_ids):
        raise WorldModelRecordError("model_state_slot_selection_overlap")
    if not set(registered_scalar_slot_ids) <= {str(item) for item in policy_slot_ids}:
        raise WorldModelRecordError("model_scalar_state_slot_not_in_policy_slot_map")
    if registered_scalar_slot_ids:
        if not candidate_only:
            raise WorldModelRecordError("model_scalar_state_candidate_scope_required")
        if model_scalar_state_initial_snapshot_ref is None or model_scalar_state_source_ref is None:
            raise WorldModelRecordError("model_scalar_state_initial_snapshot_required")
    elif (
        model_scalar_state_initial_snapshot_ref is not None
        or model_scalar_state_source_ref is not None
    ):
        raise WorldModelRecordError("model_scalar_state_initial_snapshot_without_slots")
    if not model_spec.registry_bundle_ref:
        raise WorldModelRecordError(
            "model_spec_registry_bundle_missing",
            "ModelSpec must name the registry bundle used by Foundry binding",
        )
    if not matches_artifact_store_protocol(store, CoreJSONArtifactStore):
        raise WorldModelRecordError(
            "world_model_store_core_json_reader_unsupported",
            "WMR construction requires the selected raw-manifest reader capability",
        )
    if resolved_binding_manifest_ref is not None and not candidate_only:
        raise WorldModelRecordError("world_model_semantic_input_requires_candidate_scope")
    effective_limitations = limitations or WorldModelLimitations()
    if registered_scalar_slot_ids:
        effective_limitations = effective_limitations.model_copy(
            update={
                "admissibility_blockers": tuple(
                    dict.fromkeys(
                        (
                            *effective_limitations.admissibility_blockers,
                            "model_scalar_initial_state_semantic_grounding_not_established",
                        )
                    )
                )
            }
        )
    if candidate_only and not effective_limitations.admissibility_blockers:
        raise WorldModelRecordError("candidate_only_wmr_requires_admissibility_blocker")
    data_snapshot = _load_data_snapshot(store, data_snapshot_ref)
    data_snapshot_id = _data_snapshot_version_id(data_snapshot)
    if not data_snapshot_id:
        raise WorldModelRecordError(
            "data_snapshot_version_missing",
            "DataSnapshot must carry stats.snapshot_id or notes snapshot_id:<id>",
        )
    data_forge_binding_ref = _load_data_forge_binding_ref(
        data_forge_snapshot_binding_path,
        role=data_forge_role,
    )
    from polisyos.runtime.quality.data_snapshot_lineage import (
        DataSnapshotSourceRowNotEstablishedError,
        validate_data_snapshot_owner_lineage,
    )

    try:
        lineage_result = validate_data_snapshot_owner_lineage(
            store,
            data_snapshot_ref,
            data_snapshot,
            binding_lineage_refs=data_forge_binding_ref.lineage_refs,
            candidate_only=candidate_only,
        )
        if lineage_result.required_admissibility_blockers:
            if not candidate_only:
                raise DataSnapshotSourceRowNotEstablishedError()
            effective_limitations = effective_limitations.model_copy(
                update={
                    "admissibility_blockers": tuple(
                        dict.fromkeys(
                            (
                                *effective_limitations.admissibility_blockers,
                                *lineage_result.required_admissibility_blockers,
                            )
                        )
                    )
                }
            )
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        raise WorldModelRecordError(
            "data_snapshot_owner_lineage_invalid",
            str(exc),
        ) from exc
    resolved_fabric_world_ref = _resolve_fabric_world_ref(fabric_world_ref)
    _resolve_skg_causal_prior_ref(skg_causal_prior_ref)
    substrate_registry_input_ref = (
        substrate_registry_artifact_ref
        if isinstance(substrate_registry_artifact_ref, ArtifactRef)
        else None
    )
    substrate_registry_ref = _resolve_substrate_registry_ref(
        store,
        substrate_registry,
        required_sources=required_substrate_sources,
        required_families=required_substrate_families,
        registry_artifact_ref=substrate_registry_artifact_ref,
        loaded_registry=_loaded_substrate_registry,
        selected_ref=_selected_substrate_registry_ref,
    )
    _assert_same_world_version(
        fabric_world_ref=resolved_fabric_world_ref,
        data_forge_binding_ref=data_forge_binding_ref,
        model_spec=model_spec,
        data_snapshot_ref=data_snapshot_ref,
        data_snapshot_id=data_snapshot_id,
        skg_causal_prior_ref=skg_causal_prior_ref,
        allow_candidate_skg_source_mismatch=(
            candidate_only
            and "causal_coupling_not_established" in effective_limitations.admissibility_blockers
        ),
    )

    registry_bundle_ref = registry_bundle_artifact_ref or ArtifactRef(
        artifact_id=model_spec.registry_bundle_ref,
        kind="core.registry_bundle",
        media_type="application/json",
    )
    if str(registry_bundle_ref.artifact_id) != model_spec.registry_bundle_ref:
        raise WorldModelRecordError("world_model_registry_bundle_ref_id_mismatch")
    if registered_scalar_slot_ids:
        _validate_model_scalar_state_source(
            store,
            source_ref=model_scalar_state_source_ref,
            data_snapshot_ref=data_snapshot_ref,
            registry_bundle_ref=registry_bundle_ref,
        )
    from polisyos.core.registry import load_registry_bundle_content
    from polisyos.foundry.data_plane import build_input_bindings, load_input_bindings
    from polisyos.foundry.execute.executor import load_state_snapshot

    registry_content = load_registry_bundle_content(store, registry_bundle_ref)
    if registry_content.bundle_ref != registry_bundle_ref:
        raise WorldModelRecordError("world_model_registry_bundle_view_not_preserved")
    policy_slot_map = _policy_slot_map(
        registry_content.slot_registry,
        policy_slot_ids=policy_slot_ids,
        model_agent_boolean_slot_ids=registered_boolean_slot_ids,
        model_scalar_state_slot_ids=registered_scalar_slot_ids,
    )
    # A declared model-input interface or an explicit protected-world request
    # replays the exact bindings and state views. Ordinary worlds retain their
    # historical writer profile.
    select_input_views = (
        model_spec.model_input_port_declaration_ref is not None
        or select_foundry_input_profiles
        or resolved_binding_manifest_ref is not None
        or bool(registered_boolean_slot_ids)
        or bool(registered_scalar_slot_ids)
    )
    input_bindings = build_input_bindings(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry_bundle_ref,
        rules=(
            None
            if resolved_binding_manifest_ref is not None and foundry_binding_rules is None
            else list(foundry_binding_rules or [])
        ),
        notes=[f"world_model_record_snapshot_id:{data_snapshot_id}"],
        return_selected_profile=select_input_views,
        **(
            {"resolved_binding_manifest_ref": resolved_binding_manifest_ref}
            if resolved_binding_manifest_ref is not None
            else {}
        ),
    )
    if registered_boolean_slot_ids or registered_scalar_slot_ids:
        from polisyos.core.contracts import (
            ModelAgentBooleanStateSeedRef,
            resolve_model_state_resource_limits,
        )
        from polisyos.foundry import (
            bind_model_agent_boolean_state,
            load_model_agent_boolean_state_seed,
            resolve_model_state_capacity,
            seed_model_agent_boolean_state,
        )
        from polisyos.foundry.execute import put_state_snapshot

        if input_bindings.bound_state_snapshot_ref.manifest_profile_sha256 is None:
            raise WorldModelRecordError("model_state_initial_snapshot_unselected")
        selected_model_state_limits = resolve_model_state_resource_limits(limits)
        try:
            layout_admission = resolve_model_state_capacity(
                limits=selected_model_state_limits,
                scalar_slot_ids=registered_scalar_slot_ids,
                agent_boolean_slot_ids=registered_boolean_slot_ids,
            )
        except (TypeError, ValueError) as exc:
            raise WorldModelRecordError(
                "model_state_layout_preload_capacity_not_admitted",
                str(exc),
            ) from exc
        selected_model_state_limits = layout_admission.limits
        initial_state = load_state_snapshot(
            store,
            snapshot_ref=input_bindings.bound_state_snapshot_ref,
            limits=selected_model_state_limits,
        )
        try:
            capacity_admission = resolve_model_state_capacity(
                limits=selected_model_state_limits,
                scalar_slot_ids=registered_scalar_slot_ids,
                agent_boolean_slot_ids=registered_boolean_slot_ids,
                agent_count=initial_state.agents.size,
            )
        except (TypeError, ValueError) as exc:
            raise WorldModelRecordError(
                "model_state_layout_capacity_not_admitted",
                str(exc),
            ) from exc
        selected_model_state_limits = capacity_admission.limits
        seed_ref = None
        seed = None
        if model_agent_boolean_state_seed_ref is not None:
            try:
                seed_ref = ModelAgentBooleanStateSeedRef.model_validate(
                    model_agent_boolean_state_seed_ref.model_dump(mode="python")
                )
                seed = load_model_agent_boolean_state_seed(
                    store,
                    seed_ref=seed_ref,
                    limits=selected_model_state_limits,
                )
            except (AttributeError, TypeError, ValueError) as exc:
                raise WorldModelRecordError(
                    "model_agent_boolean_state_seed_ref_invalid",
                    str(exc),
                ) from exc
            try:
                seed_capacity_admission = resolve_model_state_capacity(
                    limits=selected_model_state_limits,
                    scalar_slot_ids=registered_scalar_slot_ids,
                    agent_boolean_slot_ids=registered_boolean_slot_ids,
                    agent_count=initial_state.agents.size,
                    agent_boolean_schema_version=seed.schema_version,
                )
                if seed_capacity_admission.limits != selected_model_state_limits:
                    raise ValueError("model_state_seed_resource_profile_mismatch")
            except (TypeError, ValueError) as exc:
                raise WorldModelRecordError(
                    "model_agent_boolean_state_seed_capacity_not_admitted",
                    str(exc),
                ) from exc
        bound_model_state: BoundModelState | None = None
        if registered_scalar_slot_ids:
            if (
                model_scalar_state_initial_snapshot_ref is None
                or model_scalar_state_source_ref is None
            ):
                raise WorldModelRecordError("model_scalar_state_initial_snapshot_required")
            bound_model_state = _load_model_scalar_state_initial_snapshot(
                store,
                snapshot_ref=model_scalar_state_initial_snapshot_ref,
                source_ref=model_scalar_state_source_ref,
                base_snapshot_ref=input_bindings.bound_state_snapshot_ref,
                registry_bundle_ref=registry_bundle_ref,
                slot_ids=registered_scalar_slot_ids,
                limits=selected_model_state_limits,
            )
        # A scalar carrier was reopened and its entire non-model state was
        # reconciled with this input binding above. Keep that exact population
        # object for positional seeds when the source declares no agent IDs.
        selected_base = initial_state if bound_model_state is None else bound_model_state.state
        if registered_boolean_slot_ids:
            bound_model_state = bind_model_agent_boolean_state(
                initial_state if bound_model_state is None else bound_model_state,
                selected_registry_bundle_ref=registry_bundle_ref,
                store=store,
                slot_ids=registered_boolean_slot_ids,
                schema_version="auto" if seed is None else seed.schema_version,
                limits=selected_model_state_limits,
            )
        if seed is not None:
            if (
                artifact_ref_identity_key(seed.data_snapshot_ref)
                != artifact_ref_identity_key(data_snapshot_ref)
                or artifact_ref_identity_key(seed.registry_bundle_ref)
                != artifact_ref_identity_key(registry_bundle_ref)
                or seed.valid_time_scope != valid_time_scope
                or seed.tx_time_scope != tx_time_scope
                or tuple(item.slot_id for item in seed.slots) != registered_boolean_slot_ids
                or seed.agent_count != initial_state.agents.size
            ):
                raise WorldModelRecordError("model_agent_boolean_state_seed_binding_mismatch")
            if bound_model_state is None:
                raise WorldModelRecordError("model_agent_boolean_state_layout_missing")
            bound_model_state = seed_model_agent_boolean_state(
                bound_model_state,
                seed=seed,
                selected_data_snapshot_ref=data_snapshot_ref,
                selected_base=selected_base,
                limits=selected_model_state_limits,
            )
        if bound_model_state is None:
            raise WorldModelRecordError("model_state_initial_binding_missing")
        if registered_scalar_slot_ids and not registered_boolean_slot_ids:
            if model_scalar_state_initial_snapshot_ref is None:
                raise WorldModelRecordError("model_scalar_state_initial_snapshot_required")
            seeded_snapshot_ref = model_scalar_state_initial_snapshot_ref
        else:
            base_role = (
                "model_state_base_snapshot"
                if registered_scalar_slot_ids and registered_boolean_slot_ids
                else "model_agent_boolean_state_base_snapshot"
            )
            snapshot_inputs = [
                input_ref_from_artifact_ref(
                    input_bindings.bound_state_snapshot_ref,
                    role=base_role,
                )
            ]
            if registered_scalar_slot_ids:
                if (
                    model_scalar_state_initial_snapshot_ref is None
                    or model_scalar_state_source_ref is None
                ):
                    raise WorldModelRecordError("model_scalar_state_initial_snapshot_required")
                snapshot_inputs.extend(
                    [
                        input_ref_from_artifact_ref(
                            model_scalar_state_initial_snapshot_ref,
                            role="model_scalar_state_initial_snapshot",
                        ),
                        input_ref_from_artifact_ref(
                            model_scalar_state_source_ref,
                            role="model_scalar_state_source",
                        ),
                    ]
                )
            if seed_ref is not None:
                snapshot_inputs.append(
                    input_ref_from_artifact_ref(
                        seed_ref,
                        role="model_agent_boolean_state_seed",
                    )
                )
            seeded_snapshot_ref = put_state_snapshot(
                store,
                state=bound_model_state,
                step=int(initial_state.step),
                inputs=snapshot_inputs,
                return_selected_profile=True,
                limits=selected_model_state_limits,
            )
        input_bindings = _rebind_input_bindings_snapshot(
            store,
            input_bindings,
            new_snapshot_ref=seeded_snapshot_ref,
        )
    if select_input_views and any(
        ref.manifest_profile_sha256 is None
        for ref in (
            input_bindings.input_bindings_ref,
            input_bindings.bound_state_snapshot_ref,
            input_bindings.input_binding_report_ref,
        )
    ):
        raise WorldModelRecordError("world_model_semantic_input_views_unselected")
    persisted_bindings = load_input_bindings(store, input_bindings.input_bindings_ref)
    if str(persisted_bindings.data_snapshot_ref.artifact_id) != str(data_snapshot_ref.artifact_id):
        raise WorldModelRecordError(
            "world_substrate_version_mismatch",
            "Foundry input bindings do not point at the requested DataSnapshot",
        )

    model_spec_ref = store.put_json(
        model_spec,
        PutOptions(
            kind="ir.model_spec",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.ir.model_layer.ModelSpec",
                version=model_spec.schema_version,
            ),
        ),
    )
    if substrate_registry_ref.registry_artifact_ref is not None:
        substrate_registry_view_ref = substrate_registry_input_ref or ArtifactRef(
            artifact_id=substrate_registry_ref.registry_artifact_ref,
            kind=SUBSTRATE_REGISTRY_ARTIFACT_KIND,
            media_type="application/json",
        )
    else:
        substrate_registry_view_ref = None
    selected_graph_views = tuple(program_graph_view_refs or ())
    selected_ncm_views = tuple(ncm_view_refs or ())
    graph_views = selected_graph_views or tuple(
        _view_ref_for_id(value, kind="foundry.program_graph") for value in program_graph_refs
    )
    ncm_views = selected_ncm_views or tuple(
        _view_ref_for_id(value, kind="ir.ncm_spec") for value in ncm_refs
    )
    if tuple(str(ref.artifact_id) for ref in graph_views) != tuple(program_graph_refs):
        raise WorldModelRecordError("world_model_program_graph_view_id_mismatch")
    if tuple(str(ref.artifact_id) for ref in ncm_views) != tuple(ncm_refs):
        raise WorldModelRecordError("world_model_ncm_view_id_mismatch")
    view_refs = {
        "input.data_snapshot_ref": data_snapshot_ref,
        "input.registry_bundle_ref": registry_content.bundle_ref,
        "artifact.model_spec_ref": model_spec_ref,
        "artifact.input_bindings_ref": input_bindings.input_bindings_ref,
        "artifact.bound_state_snapshot_ref": input_bindings.bound_state_snapshot_ref,
        "artifact.input_binding_report_ref": input_bindings.input_binding_report_ref,
        "input.substrate_registry_ref": substrate_registry_view_ref,
        **{f"input.program_graph_refs.{index}": ref for index, ref in enumerate(graph_views)},
        **{f"input.ncm_refs.{index}": ref for index, ref in enumerate(ncm_views)},
    }
    use_v2_views = (
        program_graph_view_refs is not None
        or ncm_view_refs is not None
        or any(
            ref is not None and ref.manifest_profile_sha256 is not None
            for ref in view_refs.values()
        )
    )
    if use_v2_views:
        for ref in view_refs.values():
            if ref is None:
                continue
            try:
                if not store.verify(ref).ok:
                    raise ValueError("artifact verification failed")
                store.get_manifest(ref)
            except Exception as exc:
                raise WorldModelRecordError(
                    "world_model_selected_artifact_view_unresolved"
                ) from exc
    else:
        _reject_selected_manifest_views_for_wmr_v1(view_refs)
    artifact_views = (
        WorldModelArtifactViews(
            data_snapshot_ref=data_snapshot_ref,
            registry_bundle_ref=registry_content.bundle_ref,
            model_spec_ref=model_spec_ref,
            input_bindings_ref=input_bindings.input_bindings_ref,
            bound_state_snapshot_ref=input_bindings.bound_state_snapshot_ref,
            input_binding_report_ref=input_bindings.input_binding_report_ref,
            substrate_registry_ref=substrate_registry_view_ref,
            program_graph_refs=graph_views,
            ncm_refs=ncm_views,
        )
        if use_v2_views
        else None
    )
    state_slot_digest = gy_content_hash(
        {
            "bound_state_snapshot_ref": str(input_bindings.bound_state_snapshot_ref.artifact_id),
            "policy_slot_map": [binding.model_dump(mode="json") for binding in policy_slot_map],
        }
    )
    fields: dict[str, Any] = {
        "schema_version": (
            WORLD_MODEL_RECORD_SCHEMA_V2_VERSION
            if use_v2_views
            else WORLD_MODEL_RECORD_SCHEMA_VERSION
        ),
        "authority_status": "limited" if candidate_only else "bound",
        "producer_ref": producer_ref,
        "region_or_jurisdiction": region_or_jurisdiction,
        "population_scope": population_scope,
        "policy_domain": policy_domain,
        "valid_time_scope": valid_time_scope,
        "tx_time_scope": tx_time_scope,
        "resolution": resolution,
        "branch_mode": branch_mode,
        "fabric_world_ref": resolved_fabric_world_ref,
        "data_forge_binding_ref": data_forge_binding_ref,
        "simulation_model_ref": _prepare_world_simulation_model_ref(
            model_spec=model_spec,
            model_spec_ref=model_spec_ref,
            registry_bundle_ref=registry_bundle_ref,
            mechanism_refs=mechanism_refs,
            gcm_refs=gcm_refs,
            ncm_refs=ncm_refs,
            program_graph_refs=program_graph_refs,
        ),
        "foundry_binding_ref": FoundryBindingRef(
            input_bindings_ref=str(input_bindings.input_bindings_ref.artifact_id),
            bound_state_snapshot_ref=str(input_bindings.bound_state_snapshot_ref.artifact_id),
            mapping_rules_ref=str(input_bindings.input_binding_report_ref.artifact_id),
            state_slot_digest=state_slot_digest,
        ),
        "skg_causal_prior_ref": skg_causal_prior_ref,
        "substrate_registry_ref": substrate_registry_ref,
        "policy_slot_map": tuple(policy_slot_map),
        "limitations": effective_limitations,
        "deployment_update_refs": deployment_update_refs or DeploymentUpdateRefs(),
    }
    if artifact_views is not None:
        fields["artifact_views"] = artifact_views
    content_hash = world_model_record_content_hash_from_fields(fields)
    record = WorldModelRecord(
        world_model_record_id=f"world_model_record_{content_hash.removeprefix('sha256:')[:16]}",
        content_hash=content_hash,
        **fields,
    )
    record_inputs = [
        input_ref_from_artifact_ref(data_snapshot_ref, role="input.data_snapshot_ref"),
        input_ref_from_artifact_ref(registry_content.bundle_ref, role="input.registry_bundle_ref"),
        input_ref_from_artifact_ref(model_spec_ref, role="input.model_spec_ref"),
        input_ref_from_artifact_ref(
            input_bindings.input_bindings_ref,
            role="artifact.input_bindings_ref",
        ),
        input_ref_from_artifact_ref(
            input_bindings.bound_state_snapshot_ref,
            role="artifact.bound_state_snapshot_ref",
        ),
        input_ref_from_artifact_ref(
            input_bindings.input_binding_report_ref,
            role="artifact.input_binding_report_ref",
        ),
    ]
    if substrate_registry_view_ref is not None:
        record_inputs.append(
            input_ref_from_artifact_ref(
                substrate_registry_view_ref,
                role="input.substrate_registry_ref",
            )
        )
    if artifact_views is not None:
        record_inputs.extend(
            input_ref_from_artifact_ref(ref, role=f"input.program_graph_refs.{index}")
            for index, ref in enumerate(artifact_views.program_graph_refs)
        )
        record_inputs.extend(
            input_ref_from_artifact_ref(ref, role=f"input.ncm_refs.{index}")
            for index, ref in enumerate(artifact_views.ncm_refs)
        )
    if return_selected_profile:
        record_ref = persist_world_model_record(
            store, record, inputs=record_inputs, return_selected_profile=True
        )
    else:
        record_ref = persist_world_model_record(store, record, inputs=record_inputs)
    if registered_boolean_slot_ids or registered_scalar_slot_ids:
        from polisyos.foundry.execute import load_bound_model_state_snapshot

        bound_state = load_bound_model_state_snapshot(
            store,
            snapshot_ref=input_bindings.bound_state_snapshot_ref,
            limits=selected_model_state_limits,
        )
    else:
        bound_state = load_state_snapshot(
            store,
            snapshot_ref=input_bindings.bound_state_snapshot_ref,
        )
    return WorldModelBuildResult(
        record=record,
        record_ref=record_ref,
        input_bindings_ref=input_bindings.input_bindings_ref,
        input_binding_report_ref=input_bindings.input_binding_report_ref,
        bound_state_snapshot_ref=input_bindings.bound_state_snapshot_ref,
        bound_global_state=bound_state,
        data_snapshot_ref=data_snapshot_ref,
    )


def consume_world_model_record_for_simulation(
    record: WorldModelRecord,
) -> WorldModelSimulationInput:
    """Return the Foundry execution boundary resolved from a world record."""

    validated = WorldModelRecord.model_validate(record.model_dump(mode="json"))
    return WorldModelSimulationInput(
        world_model_record_id=validated.world_model_record_id,
        world_model_record_content_hash=validated.content_hash,
        schema_version=validated.schema_version,
        branch_mode=validated.branch_mode,
        input_bindings_ref=validated.foundry_binding_ref.input_bindings_ref,
        bound_state_snapshot_ref=validated.foundry_binding_ref.bound_state_snapshot_ref,
        registry_bundle_ref=validated.simulation_model_ref.registry_bundle_ref,
    )


def resolve_intervention_atom_world_binding(
    atom: InterventionAtomBinding,
    record: WorldModelRecord,
) -> ResolvedWorldModelAtomBinding:
    """Resolve an N2 atom's world hook and target slots against a concrete record.

    Args:
        atom: ``InterventionAtomBinding`` carrying the forward
            ``world_model_record_ref`` and target slots.
        record: Concrete world record candidate to bind against.

    Raises:
        WorldModelRecordError: If the atom references a different world version
            or any target slot lacks a state path in the policy-slot map.

    Returns:
        Resolved target slot bindings and Foundry state refs.
    """

    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
    )

    try:
        if not isinstance(atom, InterventionAtomBinding):
            raise TypeError("intervention_atom_binding_contract_required")
        validated_atom = InterventionAtomBinding.model_validate(atom.model_dump(mode="python"))
    except (AttributeError, TypeError, ValidationError) as exc:
        raise WorldModelRecordError(
            "intervention_atom_binding_invalid",
            str(exc),
        ) from exc
    if not validated_atom.target_world_slots:
        raise WorldModelRecordError(
            "world_slot_binding_missing",
            "an atom must resolve at least one target world slot",
        )
    validated = WorldModelRecord.model_validate(record.model_dump(mode="json"))
    accepted_refs = {
        validated.world_model_record_id,
        validated.content_hash,
    }
    if validated_atom.world_model_record_ref not in accepted_refs:
        raise WorldModelRecordError(
            "world_model_record_ref_unresolved",
            (
                f"{validated_atom.world_model_record_ref} does not name "
                f"{validated.world_model_record_id}"
            ),
        )
    resolved: list[PolicySlotBinding] = []
    for slot_id in validated_atom.target_world_slots:
        binding = validated.slot_binding(slot_id)
        if binding is None:
            raise WorldModelRecordError(
                "world_slot_binding_missing",
                f"slot {slot_id!r} has no binding in WorldModelRecord",
            )
        resolved.append(binding)
    return ResolvedWorldModelAtomBinding(
        world_model_record_id=validated.world_model_record_id,
        world_model_record_content_hash=validated.content_hash,
        schema_version=validated.schema_version,
        branch_mode=validated.branch_mode,
        target_slot_bindings=tuple(resolved),
        input_bindings_ref=validated.foundry_binding_ref.input_bindings_ref,
        bound_state_snapshot_ref=validated.foundry_binding_ref.bound_state_snapshot_ref,
    )


def persist_world_model_record(
    store: ArtifactStore,
    record: WorldModelRecord,
    *,
    inputs: Sequence[InputRef] | None = None,
    return_selected_profile: bool = False,
) -> ArtifactRef:
    """Persist a ``WorldModelRecord`` as a typed CAS artifact."""

    validated = WorldModelRecord.model_validate(record.model_dump(mode="json"))
    manifest_inputs = (
        [
            InputRef(
                artifact_id=artifact_id,
                role=role,
                manifest_profile_sha256=manifest_profile_sha256,
            )
            for artifact_id, role, manifest_profile_sha256 in _world_model_record_manifest_inputs(
                validated
            )
        ]
        if inputs is None
        else list(inputs)
    )
    payload = serialize_world_model_record_for_storage(validated)
    options = PutOptions(
        kind=WORLD_MODEL_RECORD_ARTIFACT_KIND,
        media_type="application/json",
        schema=SchemaInfo(
            name=WORLD_MODEL_RECORD_SCHEMA_NAME,
            version=validated.schema_version,
        ),
        inputs=manifest_inputs,
    )
    if type(return_selected_profile) is not bool:
        raise TypeError("world_model_record_selected_profile_request_untyped")
    if return_selected_profile:
        written = store.put_json(
            payload,
            options,
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        if (
            not isinstance(written, ArtifactRef)
            or written.manifest_profile_sha256 is None
            or written.kind != options.kind
            or written.media_type != options.media_type
        ):
            raise WorldModelRecordError("world_model_record_writer_profile_not_established")
        return written
    return store.put_json(payload, options, canon_spec=CanonSpec(forbid_floats=False))


def load_world_model_record(
    store: CoreJSONArtifactStore, ref: ArtifactRef | str
) -> WorldModelRecord:
    """Load and verify one WMR through its selected manifest and lineage."""
    from polisyos.core.artifacts import load_core_json_artifact

    selected_ref: ArtifactRef | str = ref
    try:
        if isinstance(ref, ArtifactRef):
            manifest = store.get_manifest(ref)
            if not store.verify(ref).ok:
                raise ValueError("world model artifact verification failed")
        else:
            manifest = store.get_manifest(ref)
            if not store.verify(ref).ok:
                raise ValueError("world model artifact verification failed")
        payload = load_core_json_artifact(store, selected_ref)
        record = WorldModelRecord.model_validate(payload)
        if (
            manifest.kind != WORLD_MODEL_RECORD_ARTIFACT_KIND
            or manifest.media_type != "application/json"
            or manifest.artifact_schema is None
            or manifest.artifact_schema.name != WORLD_MODEL_RECORD_SCHEMA_NAME
            or manifest.artifact_schema.version != record.schema_version
        ):
            raise ValueError("world model manifest schema mismatch")
        expected_inputs = _world_model_record_manifest_inputs(record)
        actual_inputs = tuple(
            sorted(
                (
                    str(item.artifact_id),
                    item.role,
                    item.manifest_profile_sha256,
                )
                for item in manifest.inputs
            )
        )
        if actual_inputs != expected_inputs:
            raise ValueError("world model manifest lineage mismatch")
        for view_ref in _iter_world_model_view_refs(record):
            if not store.verify(view_ref).ok:
                raise ValueError("world model selected input verification failed")
            store.get_manifest(view_ref)
        views = world_model_artifact_views(record)
        snapshot = _load_data_snapshot(store, views.data_snapshot_ref)
        from polisyos.runtime.quality.data_snapshot_lineage import (
            validate_data_snapshot_owner_lineage,
        )

        lineage_result = validate_data_snapshot_owner_lineage(
            store,
            views.data_snapshot_ref,
            snapshot,
            candidate_only=record.authority_status == "limited",
        )
        if lineage_result.required_admissibility_blockers and record.authority_status != "limited":
            raise WorldModelRecordError("world_model_record_source_row_authority_not_established")
        if not set(lineage_result.required_admissibility_blockers).issubset(
            record.limitations.admissibility_blockers
        ):
            raise WorldModelRecordError("world_model_record_source_row_limitation_missing")
        return record
    except WorldModelRecordError:
        raise
    except Exception as exc:
        raise WorldModelRecordError(
            "world_model_record_integrity_or_lineage_invalid",
            str(exc),
        ) from exc


def verify_world_model_fabric_snapshot(record: WorldModelRecord) -> None:
    """Replay a world record's exact Fabric read and its original branch cutoff."""
    if _resolve_fabric_world_ref(record.fabric_world_ref) != record.fabric_world_ref:
        raise WorldModelRecordError("world_model_record_fabric_readback_mismatch")


def verify_staged_world_model_fabric_snapshot(record: WorldModelRecord, snapshot_id: str) -> None:
    """Compare a staged snapshot with the exact and historical reads of its basis."""
    if (
        _resolve_fabric_world_ref(record.fabric_world_ref, staged_snapshot_id=snapshot_id)
        != record.fabric_world_ref
    ):
        raise WorldModelRecordError("staged_fabric_world_content_changed")


def verify_observed_world_model_correction(
    store: ArtifactStore,
    *,
    previous_world_ref: ArtifactRef,
    corrected_world_ref: ArtifactRef,
) -> VerifiedWorldModelCorrection:
    """Reopen a correction and independently replay its selected derived source."""
    from polisyos.fabric import resolve_world_snapshot

    if any(
        ref.manifest_profile_sha256 is None for ref in (previous_world_ref, corrected_world_ref)
    ):
        raise WorldModelRecordError("world_model_correction_world_profile_missing")
    previous = load_world_model_record(store, previous_world_ref)
    corrected = load_world_model_record(store, corrected_world_ref)
    previous_fabric, corrected_fabric = previous.fabric_world_ref, corrected.fabric_world_ref
    if (
        previous.branch_mode != BranchMode.OBSERVED
        or corrected.branch_mode != BranchMode.OBSERVED
        or previous.region_or_jurisdiction != corrected.region_or_jurisdiction
        or previous.population_scope != corrected.population_scope
        or previous.policy_domain != corrected.policy_domain
        or previous.resolution != corrected.resolution
        or previous.valid_time_scope != corrected.valid_time_scope
        or previous_fabric.snapshot_root != corrected_fabric.snapshot_root
        or previous_fabric.branch != corrected_fabric.branch
        or previous_fabric.world_query_policy != corrected_fabric.world_query_policy
        or previous_fabric.snapshot_id == corrected_fabric.snapshot_id
        or previous_fabric.content_query_digest == corrected_fabric.content_query_digest
    ):
        raise WorldModelRecordError("world_model_correction_scope_or_basis_mismatch")

    valid_at = _parse_correction_time(corrected_fabric.as_of_valid_time)
    previous_known_at = _parse_correction_time(previous_fabric.as_of_tx_time)
    known_at = _parse_correction_time(corrected_fabric.as_of_tx_time)
    retained_at = store.get_manifest(corrected_world_ref).created_at
    if (
        _parse_correction_time(previous_fabric.as_of_valid_time) != valid_at
        or not valid_at <= previous_known_at < known_at <= retained_at
    ):
        raise WorldModelRecordError("world_model_correction_time_order_unestablished")
    snapshot_root = Path(corrected_fabric.snapshot_root)
    previous_source = resolve_world_snapshot(snapshot_root, snapshot_id=previous_fabric.snapshot_id)
    current_source = resolve_world_snapshot(snapshot_root, branch_name=corrected_fabric.branch)
    if (
        _resolve_fabric_world_ref(previous_fabric) != previous_fabric
        or _resolve_fabric_world_ref(corrected_fabric) != corrected_fabric
        or current_source.snapshot_id != corrected_fabric.snapshot_id
        or _parse_correction_time(previous_source.as_of_tx_time) != previous_known_at
        or _parse_correction_time(current_source.as_of_tx_time) != known_at
    ):
        raise WorldModelRecordError("world_model_correction_source_head_unestablished")

    previous_snapshot = world_model_artifact_views(previous).data_snapshot_ref
    corrected_snapshot = world_model_artifact_views(corrected).data_snapshot_ref
    previous_certificate, previous_result = _replay_world_correction_source(
        store, previous_snapshot, previous_fabric
    )
    corrected_certificate, corrected_result = _replay_world_correction_source(
        store, corrected_snapshot, corrected_fabric, predecessor_world_ref=previous_world_ref
    )
    old_series, new_series = previous_result.series, corrected_result.series
    previous_value = _verify_world_correction_slot(store, previous, previous_result, valid_at)
    corrected_value = _verify_world_correction_slot(store, corrected, corrected_result, valid_at)
    if (
        previous_snapshot.artifact_id == corrected_snapshot.artifact_id
        or old_series.variable_id != new_series.variable_id
        or old_series.basis != new_series.basis
        or old_series.context != new_series.context
        or previous_value == corrected_value
    ):
        raise WorldModelRecordError("world_model_correction_derived_basis_mismatch")
    return VerifiedWorldModelCorrection(
        previous_snapshot_ref=previous_snapshot,
        corrected_snapshot_ref=corrected_snapshot,
        previous_certificate_ref=previous_certificate,
        corrected_certificate_ref=corrected_certificate,
        slot_id=new_series.variable_id,
        previous_value=previous_value,
        corrected_value=corrected_value,
        valid_at=valid_at,
        source_known_at=known_at,
        retained_at=retained_at,
    )


def _parse_correction_time(value: str | None) -> datetime:
    if value is None:
        raise WorldModelRecordError("world_model_correction_time_unestablished")
    try:
        instant = datetime.fromisoformat(value)
    except ValueError as exc:
        raise WorldModelRecordError("world_model_correction_time_unestablished") from exc
    if instant.utcoffset() is None:
        raise WorldModelRecordError("world_model_correction_time_unestablished")
    return instant


def _replay_world_correction_source(
    store: ArtifactStore,
    snapshot_ref: ArtifactRef,
    fabric: FabricWorldRef,
    *,
    predecessor_world_ref: ArtifactRef | None = None,
) -> tuple[ArtifactRef, CompositionResolution]:
    from polisyos.core.contracts import data_snapshot_reference_input_roles
    from polisyos.core.derivations import (
        DERIVATION_CERTIFICATE_KIND,
        resolve_certified_composition,
    )

    source = _load_data_snapshot(store, snapshot_ref).data_ref
    source_edges = [
        edge
        for edge in store.get_manifest(snapshot_ref).inputs
        if edge.role in data_snapshot_reference_input_roles("data_ref")
    ]
    source_id = str(source.artifact_id)
    if (
        snapshot_ref.manifest_profile_sha256 is None
        or source.manifest_profile_sha256 is None
        or len(source_edges) != 1
        or source_edges[0] != input_ref_from_artifact_ref(source, role=source_edges[0].role)
        or fabric.provenance_manifest_ref
        not in {source_id, f"cas://sha256/{source.artifact_id.hex}"}
        or not store.verify(source).ok
    ):
        raise WorldModelRecordError("world_model_correction_source_profile_mismatch")
    inputs = store.get_manifest(source).inputs
    if (
        predecessor_world_ref is not None
        and input_ref_from_artifact_ref(predecessor_world_ref, role="predecessor_world_model")
        not in inputs
    ):
        raise WorldModelRecordError("world_model_correction_predecessor_unbound")
    certificates = [edge for edge in inputs if edge.role == "derivation_certificate"]
    if len(certificates) != 1 or certificates[0].manifest_profile_sha256 is None:
        raise WorldModelRecordError("world_model_correction_derivation_unbound")
    certificate_ref = ArtifactRef(
        artifact_id=certificates[0].artifact_id,
        kind=DERIVATION_CERTIFICATE_KIND,
        media_type="application/json",
        manifest_profile_sha256=certificates[0].manifest_profile_sha256,
    )
    resolution = resolve_certified_composition(
        store,
        certificate_ref=certificate_ref,
        consumer_method_id="runtime.world_model_correction",
    )
    return certificate_ref, resolution


def _verify_world_correction_slot(
    store: ArtifactStore,
    world: WorldModelRecord,
    result: CompositionResolution,
    valid_at: datetime,
) -> Decimal:
    from polisyos.fabric import SimulationDB, WorldQueryRequest, execute_world_query
    from polisyos.foundry.execute import (
        StatePathTraversalError,
        get_state_path,
        load_state_snapshot,
    )

    series = result.series
    slot = world.slot_binding(series.variable_id)
    points = [point.value for point in series.points if point.year == valid_at.year]
    if slot is None or slot.unit != series.basis.unit or len(points) != 1:
        raise WorldModelRecordError("world_model_correction_slot_unestablished")
    views = world_model_artifact_views(world)
    snapshot = _load_data_snapshot(store, views.data_snapshot_ref)
    try:
        state = load_state_snapshot(store, snapshot_ref=views.bound_state_snapshot_ref)
        foundry_value = get_state_path(state, slot.state_path)
    except (StatePathTraversalError, ValueError) as exc:
        raise WorldModelRecordError("world_model_correction_slot_unestablished") from exc
    fabric = world.fabric_world_ref
    with SimulationDB(db_path=":memory:") as database:
        nodes = execute_world_query(
            database,
            WorldQueryRequest(
                table="world_nodes",
                columns=("node_id",),
                where={"artifact_id": str(snapshot.data_ref.artifact_id)},
                snapshot_root=fabric.snapshot_root,
                snapshot_id=fabric.snapshot_id,
                limit=2,
            ),
        )
        if len(nodes) != 1:
            raise WorldModelRecordError("world_model_correction_fact_unestablished")
        facts = execute_world_query(
            database,
            WorldQueryRequest(
                table="world_facts",
                columns=("object_value",),
                where={
                    "predicate_id": slot.slot_id,
                    "subject_id": str(nodes.iloc[0]["node_id"]),
                    "valid_time": fabric.as_of_valid_time,
                },
                snapshot_root=fabric.snapshot_root,
                snapshot_id=fabric.snapshot_id,
                limit=2,
            ),
        )
    if len(facts) != 1:
        raise WorldModelRecordError("world_model_correction_fact_unestablished")
    try:
        observed_values = tuple(
            Decimal(str(value))
            for value in (
                facts.iloc[0]["object_value"],
                snapshot.stats.get(slot.state_path),
                foundry_value,
            )
        )
    except InvalidOperation as exc:
        raise WorldModelRecordError("world_model_correction_value_mismatch") from exc
    if any(not value.is_finite() or value != points[0] for value in observed_values):
        raise WorldModelRecordError("world_model_correction_value_mismatch")
    return points[0]


def _world_model_record_manifest_inputs(
    record: WorldModelRecord,
) -> tuple[tuple[str, str, str | None], ...]:
    """Derive exact direct WMR lineage from its versioned view contract."""

    views = world_model_artifact_views(record)
    expected = [
        (views.data_snapshot_ref, "input.data_snapshot_ref"),
        (views.registry_bundle_ref, "input.registry_bundle_ref"),
        (views.model_spec_ref, "input.model_spec_ref"),
        (views.input_bindings_ref, "artifact.input_bindings_ref"),
        (views.bound_state_snapshot_ref, "artifact.bound_state_snapshot_ref"),
        (views.input_binding_report_ref, "artifact.input_binding_report_ref"),
    ]
    if views.substrate_registry_ref is not None:
        expected.append((views.substrate_registry_ref, "input.substrate_registry_ref"))
    expected.extend(
        (ref, f"input.program_graph_refs.{index}")
        for index, ref in enumerate(views.program_graph_refs)
    )
    expected.extend((ref, f"input.ncm_refs.{index}") for index, ref in enumerate(views.ncm_refs))
    return tuple(
        sorted(
            (
                str(ref.artifact_id),
                role,
                ref.manifest_profile_sha256,
            )
            for ref, role in expected
        )
    )


def _iter_world_model_view_refs(record: WorldModelRecord) -> tuple[ArtifactRef, ...]:
    """Return every direct selected CAS view, preserving its declared selector."""

    views = world_model_artifact_views(record)
    refs = [
        views.data_snapshot_ref,
        views.registry_bundle_ref,
        views.model_spec_ref,
        views.input_bindings_ref,
        views.bound_state_snapshot_ref,
        views.input_binding_report_ref,
        *views.program_graph_refs,
        *views.ncm_refs,
    ]
    if views.substrate_registry_ref is not None:
        refs.append(views.substrate_registry_ref)
    return tuple(refs)


def _load_data_snapshot(store: CoreJSONArtifactStore, ref: ArtifactRef) -> DataSnapshot:
    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.contracts import DataSnapshot

    return validate_core_model_json_artifact(DataSnapshot, store, ref)


def _data_snapshot_version_id(snapshot: DataSnapshot) -> str:
    stats = getattr(snapshot, "stats", None)
    if isinstance(stats, Mapping):
        value = stats.get("snapshot_id") or stats.get("version_id")
        if value:
            return str(value)
    notes = getattr(snapshot, "notes", None) or []
    for note in notes:
        text = str(note)
        if text.startswith("snapshot_id:"):
            return text.split(":", 1)[1].strip()
    return ""


def _load_data_forge_binding_ref(path: str | Path, *, role: str) -> DataForgeBindingRef:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("schema_version") != _DATA_FORGE_SNAPSHOT_BINDING_SCHEMA_VERSION:
        raise WorldModelRecordError(
            "data_forge_snapshot_binding_schema_mismatch",
            str(payload.get("schema_version")),
        )
    rows = payload.get("bindings")
    if not isinstance(rows, list) or not rows:
        raise WorldModelRecordError("data_forge_snapshot_binding_missing")
    selected = None
    for row in rows:
        if isinstance(row, Mapping) and str(row.get("role") or "") == role:
            selected = row
            break
    if selected is None:
        raise WorldModelRecordError(
            "data_forge_snapshot_binding_role_missing",
            f"role {role!r} not found",
        )
    snapshot_id = str(payload.get("snapshot_id") or "")
    row_snapshot_id = str(selected.get("snapshot_id") or "")
    if not snapshot_id or row_snapshot_id != snapshot_id:
        raise WorldModelRecordError(
            "data_forge_snapshot_binding_snapshot_mismatch",
            f"{row_snapshot_id!r} != {snapshot_id!r}",
        )
    return DataForgeBindingRef(
        snapshot_id=snapshot_id,
        release_id=str(payload.get("release_id") or selected.get("release_id") or ""),
        role=role,
        read_api_identity=str(selected.get("read_api_identity") or ""),
        snapshot_ref=str(selected.get("snapshot_ref") or ""),
        merkle_root=str(selected.get("merkle_root") or ""),
        data_hash=str(selected.get("data_hash") or ""),
        claim_requirement_bindings=tuple(
            dict(item)
            for item in selected.get("claim_requirement_bindings") or []
            if isinstance(item, Mapping)
        ),
        quality_gate_refs=_quality_gate_refs(selected.get("quality_gates")),
        lineage_refs=tuple(str(item) for item in selected.get("lineage_refs") or []),
        provenance_manifest_ref=str(
            selected.get("provenance_manifest_ref") or payload.get("provenance_manifest_ref") or ""
        ),
        binding_path=str(Path(path)),
    )


def _quality_gate_refs(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    refs: list[str] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        ref = item.get("artifact_id") or item.get("name")
        if ref:
            refs.append(str(ref))
    return tuple(refs)


def _resolve_fabric_world_ref(
    fabric_world_ref: FabricWorldRef, *, staged_snapshot_id: str | None = None
) -> FabricWorldRef:
    """Resolve Fabric snapshot and branch refs through the Fabric owner."""

    root = Path(fabric_world_ref.snapshot_root)
    if not root.exists():
        raise WorldModelRecordError(
            "fabric_world_snapshot_unresolved",
            f"snapshot_root does not exist: {root}",
        )

    import polisyos.fabric as fabric

    try:
        exact_snapshot_id = staged_snapshot_id or fabric_world_ref.snapshot_id
        exact_snapshot = fabric.resolve_world_snapshot(
            root,
            snapshot_id=exact_snapshot_id,
        )
        branch_snapshot = fabric.resolve_world_snapshot(
            root,
            branch_name=fabric_world_ref.branch,
            as_of_tx_time=fabric_world_ref.as_of_tx_time,
            as_of_valid_time=fabric_world_ref.as_of_valid_time,
        )
        if (
            exact_snapshot.snapshot_id != exact_snapshot_id
            or branch_snapshot.snapshot_id != fabric_world_ref.snapshot_id
        ):
            raise WorldModelRecordError(
                "fabric_world_snapshot_unresolved",
                (
                    f"branch {fabric_world_ref.branch!r} resolves to "
                    f"{branch_snapshot.snapshot_id!r}, not {fabric_world_ref.snapshot_id!r}"
                ),
            )
        with fabric.SimulationDB(db_path=":memory:") as fabric_db:
            exact_frame = fabric.execute_world_query(
                fabric_db,
                fabric.WorldQueryRequest(
                    table="world_nodes",
                    columns=("node_id", "kind", "label", "artifact_id", "props_ref"),
                    order_by=("node_id",),
                    snapshot_root=root,
                    snapshot_id=exact_snapshot.snapshot_id,
                    limit=100_000,
                ),
            )
            branch_frame = fabric.execute_world_query(
                fabric_db,
                fabric.WorldQueryRequest(
                    table="world_nodes",
                    columns=("node_id", "kind", "label", "artifact_id", "props_ref"),
                    order_by=("node_id",),
                    snapshot_root=root,
                    branch=fabric_world_ref.branch,
                    as_of_tx_time=fabric_world_ref.as_of_tx_time,
                    as_of_valid_time=fabric_world_ref.as_of_valid_time,
                    limit=100_000,
                ),
            )
        signal = _fabric_world_content_signal(
            exact_frame=exact_frame,
            branch_frame=branch_frame,
        )
        return fabric_world_ref.model_copy(
            update={
                "content_query_digest": signal.digest,
                "content_query_row_count": signal.row_count,
            }
        )
    except WorldModelRecordError:
        raise
    except fabric.WorldQueryError as exc:
        raise WorldModelRecordError("fabric_world_not_queryable", str(exc)) from exc
    except (FileNotFoundError, TypeError, ValueError, OSError) as exc:
        raise WorldModelRecordError("fabric_world_snapshot_unresolved", str(exc)) from exc


def _fabric_world_content_signal(
    *,
    exact_frame: _FabricQueryFrame,
    branch_frame: _FabricQueryFrame,
) -> _FabricWorldContentSignal:
    exact_rows = _fabric_query_rows(exact_frame, label="snapshot_id")
    branch_rows = _fabric_query_rows(branch_frame, label="branch")
    if not exact_rows:
        raise WorldModelRecordError(
            "fabric_world_empty",
            "Fabric snapshot query returned no world_nodes rows",
        )
    if not branch_rows:
        raise WorldModelRecordError(
            "fabric_world_as_of_empty",
            "Fabric branch/as-of query returned no world_nodes rows",
        )
    return _FabricWorldContentSignal(
        digest=gy_content_hash(
            {
                "fabric_world_content_query": {
                    "table": "world_nodes",
                    "exact_snapshot_rows": exact_rows,
                    "exact_snapshot_row_count": len(exact_rows),
                    "branch_as_of_rows": branch_rows,
                    "branch_as_of_row_count": len(branch_rows),
                }
            }
        ),
        row_count=len(exact_rows),
    )


def _fabric_query_rows(
    frame: _FabricQueryFrame,
    *,
    label: str,
) -> tuple[dict[str, Any], ...]:
    if not hasattr(frame, "to_dict") or not hasattr(frame, "columns"):
        raise WorldModelRecordError(
            "fabric_world_not_queryable",
            f"Fabric {label} query did not return a DataFrame-like result",
        )
    columns = tuple(str(column) for column in frame.columns)
    if "node_id" not in columns:
        raise WorldModelRecordError(
            "fabric_world_not_queryable",
            f"Fabric {label} query result is missing node_id",
        )
    raw_rows = frame.to_dict(orient="records")
    if not isinstance(raw_rows, list):
        raise WorldModelRecordError(
            "fabric_world_not_queryable",
            f"Fabric {label} query result cannot be serialized",
        )
    return tuple(
        {
            str(key): _json_scalar(value)
            for key, value in sorted(row.items(), key=lambda item: str(item[0]))
        }
        for row in raw_rows
        if isinstance(row, Mapping)
    )


def _json_scalar(value: object) -> object:
    if value is None:
        return None
    try:
        if value != value:
            return None
    except (TypeError, ValueError):
        pass
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return item()
        except (TypeError, ValueError):
            pass
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    return value


def _resolve_skg_causal_prior_ref(skg_causal_prior_ref: SkgCausalPriorRef) -> None:
    """Resolve SKG snapshot refs and versions through the SKG query owner."""

    try:
        parsed = _parse_skg_snapshot_ref(skg_causal_prior_ref.skg_snapshot_ref)
    except WorldModelRecordError as exc:
        raise WorldModelRecordError("skg_prior_ref_unresolved", str(exc)) from exc
    if str(parsed.version_id) != str(skg_causal_prior_ref.skg_version_id):
        raise WorldModelRecordError(
            "skg_prior_ref_unresolved",
            (
                "skg_snapshot_ref version does not match skg_version_id: "
                f"{parsed.version_id} != {skg_causal_prior_ref.skg_version_id}"
            ),
        )
    if not parsed.db_path.exists():
        raise WorldModelRecordError(
            "skg_prior_ref_unresolved",
            f"SKG DuckDB path does not exist: {parsed.db_path}",
        )

    import polisyos.data_forge as data_forge

    query = data_forge.read_api.academic.SKGQuery(
        db_path=parsed.db_path,
        index_dir=parsed.db_path.parent / "index",
    )
    try:
        if not query.has_skg_version_id(version_id=parsed.version_id):
            raise WorldModelRecordError(
                "skg_prior_ref_unresolved",
                f"SKG version not found: {parsed.version_id}",
            )
        owner_ref = query.skg_snapshot_ref(version_id=parsed.version_id)
    except WorldModelRecordError:
        raise
    except (TypeError, ValueError, OSError) as exc:
        raise WorldModelRecordError("skg_prior_ref_unresolved", str(exc)) from exc
    finally:
        query.close()
    if owner_ref is None:
        raise WorldModelRecordError(
            "skg_prior_ref_unresolved",
            f"SKG owner returned no snapshot ref for version {parsed.version_id}",
        )
    if _normalize_skg_snapshot_ref(owner_ref) != _normalize_skg_snapshot_ref(
        skg_causal_prior_ref.skg_snapshot_ref
    ):
        raise WorldModelRecordError(
            "skg_prior_ref_unresolved",
            f"{skg_causal_prior_ref.skg_snapshot_ref!r} does not resolve to {owner_ref!r}",
        )


def _load_substrate_registry_artifact_ref(
    store: CoreJSONArtifactStore,
    ref: ArtifactRef | str,
    *,
    loaded_registry: SubstrateRegistry | None = None,
) -> tuple[ArtifactRef, SubstrateRegistry]:
    """Normalize and load one persisted S0 registry artifact from this CAS."""

    try:
        if isinstance(ref, ArtifactRef):
            if ref.kind != SUBSTRATE_REGISTRY_ARTIFACT_KIND or ref.media_type != "application/json":
                raise ValueError("substrate registry artifact kind or media type is invalid")
            artifact_id = ArtifactID.model_validate(str(ref.artifact_id))
            profile_sha256 = ref.manifest_profile_sha256
        elif isinstance(ref, str):
            artifact_id = ArtifactID.model_validate(ref)
            profile_sha256 = None
        else:
            raise TypeError("substrate registry artifact ref must be ArtifactRef or sha256 string")
        normalized = ArtifactRef(
            artifact_id=artifact_id,
            kind=SUBSTRATE_REGISTRY_ARTIFACT_KIND,
            media_type="application/json",
            manifest_profile_sha256=profile_sha256,
        )
        loaded = (
            load_substrate_registry(store, normalized)
            if loaded_registry is None or normalized.manifest_profile_sha256 is not None
            else SubstrateRegistry.model_validate(loaded_registry.model_dump(mode="json"))
        )
    except Exception as exc:
        raise WorldModelRecordError(
            "substrate_registry_artifact_ref_invalid",
            "supplied substrate registry ref is not a valid persisted CAS artifact",
        ) from exc
    return normalized, loaded


def _substrate_registry_entries_for_comparison(
    registry: SubstrateRegistry,
) -> tuple[dict[str, Any], ...]:
    """Return complete, deterministic registry-entry projections for equality."""

    return tuple(
        sorted(
            (entry.model_dump(mode="json") for entry in registry.entries),
            key=lambda entry: (
                str(entry["source_id"]),
                str(entry["family_id"]),
                str(entry["layer"]),
                str(entry["entry_content_hash"]),
            ),
        )
    )


def _resolved_substrate_entry_ref_from_registry_entry(
    entry: SubstrateRegistryEntry,
) -> ResolvedSubstrateEntryRef:
    """Project one canonical registry entry into its WMR resolved reference."""

    return ResolvedSubstrateEntryRef(
        source_id=entry.source_id,
        family_id=entry.family_id,
        layer=entry.layer,
        coverage_score=entry.coverage.coverage_score,
        trust_tier=entry.trust_tier.tier,
        trust_cap=entry.trust_tier.trust_cap,
        identification_mode=entry.identification_mode,
        schema_regime_id=entry.schema_regime.schema_regime_id,
        data_version=entry.data_version,
        snapshot_id=entry.snapshot_id,
        source_snapshot_id=entry.source_snapshot_id,
        entry_content_hash=entry.entry_content_hash,
    )


def _resolve_substrate_registry_ref(
    store: CoreJSONArtifactStore,
    substrate_registry: SubstrateRegistry,
    *,
    required_sources: Sequence[str],
    required_families: Sequence[str],
    registry_artifact_ref: ArtifactRef | str | None,
    loaded_registry: SubstrateRegistry | None = None,
    selected_ref: SubstrateRegistryRef | None = None,
) -> SubstrateRegistryRef:
    validated = SubstrateRegistry.model_validate(substrate_registry.model_dump(mode="json"))
    normalized_registry_ref: ArtifactRef | None = None
    if registry_artifact_ref is not None:
        normalized_registry_ref, persisted_registry = _load_substrate_registry_artifact_ref(
            store,
            registry_artifact_ref,
            loaded_registry=loaded_registry,
        )
        if (
            persisted_registry.substrate_version_id != validated.substrate_version_id
            or persisted_registry.content_hash != validated.content_hash
            or _substrate_registry_entries_for_comparison(persisted_registry)
            != _substrate_registry_entries_for_comparison(validated)
        ):
            raise WorldModelRecordError(
                "substrate_registry_artifact_ref_content_mismatch",
                "persisted registry does not match the supplied in-memory registry",
            )
        validated = persisted_registry
    if selected_ref is not None:
        if required_sources or required_families:
            raise WorldModelRecordError("substrate_registry_exact_selection_conflicts_with_filters")
        try:
            selected = SubstrateRegistryRef.model_validate(selected_ref.model_dump(mode="python"))
        except (AttributeError, TypeError, ValueError) as exc:
            raise WorldModelRecordError(
                "substrate_registry_exact_selection_invalid", str(exc)
            ) from exc
        if (
            selected.substrate_version_id != validated.substrate_version_id
            or selected.content_hash != validated.content_hash
        ):
            raise WorldModelRecordError("substrate_registry_exact_selection_version_mismatch")
        expected_legacy_locator = (
            f"substrate-registry://{validated.substrate_version_id}/"
            f"{validated.content_hash.removeprefix('sha256:')}"
        )
        allowed_locators = {None, expected_legacy_locator}
        if normalized_registry_ref is not None:
            allowed_locators.add(str(normalized_registry_ref.artifact_id))
        if selected.registry_artifact_ref not in allowed_locators:
            raise WorldModelRecordError("substrate_registry_exact_selection_artifact_mismatch")
        selected_hashes = tuple(entry.entry_content_hash for entry in selected.resolved_entries)
        if len(selected_hashes) != len(set(selected_hashes)):
            raise WorldModelRecordError("substrate_registry_exact_selection_duplicate_entry")
        entries_by_hash: dict[str, list[SubstrateRegistryEntry]] = {}
        for entry in validated.entries:
            entries_by_hash.setdefault(entry.entry_content_hash, []).append(entry)
        requested: dict[str, SubstrateRegistryEntry] = {}
        for selected_entry in selected.resolved_entries:
            matches = entries_by_hash.get(selected_entry.entry_content_hash, [])
            if not matches:
                raise WorldModelRecordError("substrate_registry_exact_selection_entry_missing")
            if len(matches) != 1:
                raise WorldModelRecordError("substrate_registry_exact_selection_entry_ambiguous")
            entry = matches[0]
            if _resolved_substrate_entry_ref_from_registry_entry(entry) != selected_entry:
                raise WorldModelRecordError(
                    "substrate_registry_exact_selection_projection_mismatch"
                )
            requested[selected_entry.entry_content_hash] = entry
        ordered = sorted(
            requested.values(),
            key=lambda item: (item.layer.value, item.source_id, item.family_id),
        )
        return SubstrateRegistryRef(
            substrate_version_id=validated.substrate_version_id,
            content_hash=validated.content_hash,
            registry_artifact_ref=(
                str(normalized_registry_ref.artifact_id)
                if normalized_registry_ref is not None
                else selected.registry_artifact_ref
            ),
            resolved_entries=tuple(
                _resolved_substrate_entry_ref_from_registry_entry(entry) for entry in ordered
            ),
        )
    resolved: list[SubstrateRegistryEntry] = []
    try:
        for source_id in required_sources:
            resolved.extend(validated.resolve(source_id=source_id))
        for family_id in required_families:
            resolved.extend(validated.resolve(family_id=family_id))
    except SubstrateRegistryError as exc:
        raise WorldModelRecordError(exc.code, str(exc)) from exc
    if not required_sources and not required_families:
        resolved = list(validated.entries)
    unique = {
        entry.registry_key: entry
        for entry in sorted(
            resolved,
            key=lambda item: (item.layer.value, item.source_id, item.family_id),
        )
    }
    if not unique:
        raise WorldModelRecordError("substrate_registry_entries_missing")
    return SubstrateRegistryRef(
        substrate_version_id=validated.substrate_version_id,
        content_hash=validated.content_hash,
        registry_artifact_ref=(
            str(normalized_registry_ref.artifact_id)
            if normalized_registry_ref is not None
            else None
        ),
        resolved_entries=tuple(
            _resolved_substrate_entry_ref_from_registry_entry(entry) for entry in unique.values()
        ),
    )


def _parse_skg_snapshot_ref(raw_ref: str) -> _ParsedSkgSnapshotRef:
    prefix = "duckdb://"
    if not raw_ref.startswith(prefix):
        raise WorldModelRecordError("skg_prior_ref_unresolved", "SKG ref must use duckdb://")
    locator = raw_ref.removeprefix(prefix)
    path_text, separator, version_text = locator.partition("#v")
    if not path_text or separator != "#v" or not version_text:
        raise WorldModelRecordError(
            "skg_prior_ref_unresolved",
            f"SKG ref must include a DuckDB path and #v version: {raw_ref}",
        )
    try:
        version_id = int(version_text)
    except ValueError as exc:
        raise WorldModelRecordError(
            "skg_prior_ref_unresolved",
            f"SKG version is not an integer: {version_text}",
        ) from exc
    return _ParsedSkgSnapshotRef(db_path=Path(path_text), version_id=version_id)


def _assert_same_world_version(
    *,
    fabric_world_ref: FabricWorldRef,
    data_forge_binding_ref: DataForgeBindingRef,
    model_spec: ModelSpec,
    data_snapshot_ref: ArtifactRef,
    data_snapshot_id: str,
    skg_causal_prior_ref: SkgCausalPriorRef,
    allow_candidate_skg_source_mismatch: bool = False,
) -> None:
    snapshot_ids = {
        "fabric_world_ref.snapshot_id": fabric_world_ref.snapshot_id,
        "data_forge_binding_ref.snapshot_id": data_forge_binding_ref.snapshot_id,
        "data_snapshot_ref.snapshot_id": data_snapshot_id,
    }
    if (
        not allow_candidate_skg_source_mismatch
        or skg_causal_prior_ref.source_data_snapshot_id == data_snapshot_id
    ):
        snapshot_ids["skg_causal_prior_ref.source_data_snapshot_id"] = (
            skg_causal_prior_ref.source_data_snapshot_id
        )
    if len(set(snapshot_ids.values())) != 1:
        raise WorldModelRecordError(
            "world_substrate_version_mismatch",
            json.dumps(snapshot_ids, sort_keys=True),
        )
    if model_spec.data_snapshot_ref != str(data_snapshot_ref.artifact_id):
        raise WorldModelRecordError(
            "world_substrate_version_mismatch",
            (
                "ModelSpec.data_snapshot_ref does not match the Fabric "
                f"DataSnapshot CAS ref: {model_spec.data_snapshot_ref} != "
                f"{data_snapshot_ref.artifact_id}"
            ),
        )


def _load_model_scalar_state_initial_snapshot(
    store: CoreJSONArtifactStore,
    *,
    snapshot_ref: ArtifactRef,
    source_ref: ArtifactRef,
    base_snapshot_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
    slot_ids: tuple[str, ...],
    limits: ModelStateResourceLimits | None = None,
) -> BoundModelState:
    """Reopen an exact candidate state without assigning defaults or aggregating data."""

    from polisyos.core.contracts import StateSnapshotRef
    from polisyos.foundry import ModelScalarStateAccessError, read_model_scalar_state_slot
    from polisyos.foundry.execute import load_bound_model_state_snapshot, load_state_snapshot

    if (
        snapshot_ref.kind != "foundry.state_snapshot"
        or snapshot_ref.media_type != "application/json"
        or snapshot_ref.manifest_profile_sha256 is None
        or base_snapshot_ref.manifest_profile_sha256 is None
    ):
        raise WorldModelRecordError("model_scalar_state_initial_snapshot_selected_ref_required")
    try:
        selected_snapshot_ref = StateSnapshotRef.model_validate(
            snapshot_ref.model_dump(mode="python")
        )
        manifest = store.get_manifest(selected_snapshot_ref)
        if (
            artifact_ref_identity_key(artifact_ref_for_manifest(manifest))
            != artifact_ref_identity_key(selected_snapshot_ref)
            or not store.verify(selected_snapshot_ref).ok
        ):
            raise ValueError("model scalar state initial snapshot selected view did not verify")
        expected_inputs = {
            "model_scalar_state_base_snapshot": input_ref_from_artifact_ref(
                base_snapshot_ref,
                role="model_scalar_state_base_snapshot",
            ),
            "model_scalar_state_source": input_ref_from_artifact_ref(
                source_ref,
                role="model_scalar_state_source",
            ),
        }
        if any(
            [edge for edge in manifest.inputs if edge.role == role] != [expected]
            for role, expected in expected_inputs.items()
        ):
            raise WorldModelRecordError("model_scalar_state_initial_snapshot_lineage_mismatch")
        bound_state = load_bound_model_state_snapshot(
            store,
            snapshot_ref=selected_snapshot_ref,
            limits=limits,
        )
    except WorldModelRecordError:
        raise
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise WorldModelRecordError("model_scalar_state_initial_snapshot_unresolved") from exc

    layout = bound_state.layout
    if (
        layout is None
        or bound_state.layout_ref is None
        or artifact_ref_identity_key(layout.registry_bundle_ref)
        != artifact_ref_identity_key(registry_bundle_ref)
        or tuple(item.slot_id for item in layout.slots) != slot_ids
        or bound_state.agent_boolean_layout is not None
    ):
        raise WorldModelRecordError("model_scalar_state_initial_snapshot_layout_mismatch")
    try:
        for slot_id in slot_ids:
            read_model_scalar_state_slot(
                bound_state,
                slot_id=slot_id,
                selected_registry_bundle_ref=registry_bundle_ref,
                selected_layout_sha256=layout.layout_sha256,
            )
    except (KeyError, ModelScalarStateAccessError) as exc:
        raise WorldModelRecordError("model_scalar_state_initial_slot_unknown") from exc

    base_state = load_state_snapshot(store, snapshot_ref=base_snapshot_ref, limits=limits)
    if not _state_matches_selected_base(bound_state.state, base_state):
        raise WorldModelRecordError("model_scalar_state_initial_base_snapshot_mismatch")
    return bound_state


def _state_matches_selected_base(candidate: object, base: object) -> bool:
    """Compare every non-model-state value against the exact selected base state."""

    if not is_dataclass(candidate) or not is_dataclass(base):
        return False
    candidate_without_model_state = replace(
        candidate,
        model_scalar_state=None,
        model_agent_boolean_state=None,
    )
    base_without_model_state = replace(
        base,
        model_scalar_state=None,
        model_agent_boolean_state=None,
    )
    return _state_value_equal(candidate_without_model_state, base_without_model_state)


def _state_value_equal(left: object, right: object) -> bool:
    """Compare nested Foundry state values without coercing semantic slot identities."""

    import numpy as np

    if left is None or right is None:
        return left is None and right is None
    if is_dataclass(left) or is_dataclass(right):
        if type(left) is not type(right) or not is_dataclass(left) or not is_dataclass(right):
            return False
        return all(
            _state_value_equal(getattr(left, item.name), getattr(right, item.name))
            for item in fields(left)
        )
    if isinstance(left, Mapping) or isinstance(right, Mapping):
        if (
            not isinstance(left, Mapping)
            or not isinstance(right, Mapping)
            or set(left) != set(right)
        ):
            return False
        return all(_state_value_equal(left[key], right[key]) for key in left)
    if isinstance(left, (tuple, list)) or isinstance(right, (tuple, list)):
        if type(left) is not type(right) or len(left) != len(right):
            return False
        return all(_state_value_equal(a, b) for a, b in zip(left, right, strict=True))
    try:
        return bool(np.array_equal(np.asarray(left), np.asarray(right)))
    except (TypeError, ValueError):
        try:
            return bool(left == right)
        except (TypeError, ValueError):
            return False


def _validate_model_scalar_state_source(
    store: CoreJSONArtifactStore,
    *,
    source_ref: ArtifactRef | None,
    data_snapshot_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
) -> None:
    """Bind candidate scalar-state lineage to selected data and registry views."""

    if (
        source_ref is None
        or source_ref.manifest_profile_sha256 is None
        or data_snapshot_ref.manifest_profile_sha256 is None
        or registry_bundle_ref.manifest_profile_sha256 is None
    ):
        raise WorldModelRecordError("model_scalar_state_source_selected_views_required")
    try:
        manifest = store.get_manifest(source_ref)
        if artifact_ref_for_manifest(manifest) != source_ref or not store.verify(source_ref).ok:
            raise ValueError("model scalar source selected view did not verify")
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise WorldModelRecordError("model_scalar_state_source_unresolved") from exc
    expected_by_role = {
        "model_scalar_state_data_snapshot": input_ref_from_artifact_ref(
            data_snapshot_ref,
            role="model_scalar_state_data_snapshot",
        ),
        "model_scalar_state_registry_bundle": input_ref_from_artifact_ref(
            registry_bundle_ref,
            role="model_scalar_state_registry_bundle",
        ),
    }
    for role, expected in expected_by_role.items():
        actual = [edge for edge in manifest.inputs if edge.role == role]
        if actual != [expected]:
            raise WorldModelRecordError("model_scalar_state_source_binding_mismatch")


def _policy_slot_map(
    slot_registry: SlotRegistry,
    *,
    policy_slot_ids: Sequence[str],
    model_agent_boolean_slot_ids: Sequence[str] = (),
    model_scalar_state_slot_ids: Sequence[str] = (),
) -> tuple[PolicySlotBinding, ...]:
    if not policy_slot_ids:
        raise WorldModelRecordError("policy_slot_map_missing")
    bindings: list[PolicySlotBinding] = []
    registered_boolean_ids = set(model_agent_boolean_slot_ids)
    registered_scalar_ids = set(model_scalar_state_slot_ids)
    if registered_boolean_ids & registered_scalar_ids:
        raise WorldModelRecordError("model_state_slot_selection_overlap")
    for slot_id in policy_slot_ids:
        slot = slot_registry.slots.get(str(slot_id))
        state_path = None if slot is None else getattr(slot, "state_path", None)
        if slot is None:
            raise WorldModelRecordError(
                "world_slot_state_path_missing",
                f"slot {slot_id!r} is absent from the selected registry",
            )
        slot_key = str(slot_id)
        if state_path is None and slot_key not in registered_boolean_ids | registered_scalar_ids:
            raise WorldModelRecordError(
                "world_slot_state_path_missing",
                f"slot {slot_id!r} has no state_path and was not selected as model state",
            )
        if (
            state_path is None
            and slot_key in registered_boolean_ids
            and (
                getattr(getattr(slot, "scope", None), "value", slot.scope) != "per_agent"
                or getattr(getattr(slot, "kind", None), "value", slot.kind) != "stock"
                or getattr(getattr(slot, "value_type", None), "value", slot.value_type) != "bool"
                or getattr(slot, "dtype", None) != "bool"
                or getattr(slot, "shape", None) not in (None, [])
            )
        ):
            raise WorldModelRecordError("world_model_agent_boolean_slot_profile_unsupported")
        if slot_key in registered_scalar_ids and (
            state_path is not None
            or getattr(getattr(slot, "scope", None), "value", slot.scope) != "global"
            or getattr(getattr(slot, "kind", None), "value", slot.kind) != "stock"
            or getattr(getattr(slot, "value_type", None), "value", slot.value_type) != "decimal"
            or getattr(slot, "dtype", None) != "float32"
            or getattr(slot, "shape", None) != []
            or getattr(slot, "unit", None) is None
        ):
            raise WorldModelRecordError("world_model_scalar_state_slot_profile_unsupported")
        unit = getattr(getattr(slot, "unit", None), "unit_id", None)
        scope = getattr(getattr(slot, "scope", None), "value", getattr(slot, "scope", None))
        kind = getattr(getattr(slot, "kind", None), "value", getattr(slot, "kind", None))
        bindings.append(
            PolicySlotBinding(
                slot_id=str(slot_id),
                state_path=None if state_path is None else str(state_path),
                unit=None if unit is None else str(unit),
                entity_scope=str(scope),
                temporal_granularity=str(kind or "unspecified"),
            )
        )
    return tuple(bindings)


def _rebind_input_bindings_snapshot(
    store: ArtifactStore,
    build: InputBindingsBuildResult,
    *,
    new_snapshot_ref: StateSnapshotRef,
) -> InputBindingsBuildResult:
    """Persist bindings and report against a new selected state snapshot."""

    from polisyos.foundry.data_plane import load_input_bindings

    old_snapshot_ref = build.bound_state_snapshot_ref
    if (
        old_snapshot_ref.manifest_profile_sha256 is None
        or new_snapshot_ref.manifest_profile_sha256 is None
    ):
        raise WorldModelRecordError("model_state_rebinding_selected_snapshot_required")
    old_bindings_manifest = store.get_manifest(build.input_bindings_ref)
    bindings = load_input_bindings(store, build.input_bindings_ref)
    updated_bindings = FoundryInputBindings.model_validate(
        bindings.model_copy(update={"bound_state_snapshot_ref": new_snapshot_ref}).model_dump(
            mode="python"
        )
    )
    binding_inputs: list[InputRef] = []
    replaced_state_edges = 0
    for edge in old_bindings_manifest.inputs:
        if edge.role == "artifact.bound_state_snapshot_ref":
            if artifact_ref_identity_key(
                ArtifactRef(
                    artifact_id=edge.artifact_id,
                    kind="foundry.state_snapshot",
                    media_type="application/json",
                    manifest_profile_sha256=edge.manifest_profile_sha256,
                )
            ) != artifact_ref_identity_key(old_snapshot_ref):
                raise WorldModelRecordError("model_state_rebinding_old_snapshot_edge_mismatch")
            binding_inputs.append(
                input_ref_from_artifact_ref(
                    new_snapshot_ref,
                    role="artifact.bound_state_snapshot_ref",
                )
            )
            replaced_state_edges += 1
        else:
            binding_inputs.append(edge)
    if replaced_state_edges != 1:
        raise WorldModelRecordError("model_state_rebinding_snapshot_edge_missing")
    new_bindings_ref = store.put_json(
        updated_bindings,
        PutOptions(
            kind=FoundryInputBindings.ARTIFACT_KIND,
            media_type=FoundryInputBindings.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=FoundryInputBindings.ARTIFACT_SCHEMA_NAME,
                version=updated_bindings.schema_version,
            ),
            inputs=binding_inputs,
        ),
        return_selected_profile=True,
    )
    selected_bindings_ref = FoundryInputBindingsRef.model_validate(
        new_bindings_ref.model_dump(mode="python")
    )

    old_report_manifest = store.get_manifest(build.input_binding_report_ref)
    report_payload = load_core_json_artifact(store, build.input_binding_report_ref)
    if not isinstance(report_payload, dict):
        raise WorldModelRecordError("model_state_rebinding_report_payload_invalid")
    report_payload = dict(report_payload)
    report_payload["bound_state_snapshot_ref"] = new_snapshot_ref.model_dump(mode="json")
    if "input_bindings_ref" in report_payload:
        report_payload["input_bindings_ref"] = selected_bindings_ref.model_dump(mode="json")
    report_inputs: list[InputRef] = []
    replaced_report_bindings = 0
    replaced_report_state = 0
    for edge in old_report_manifest.inputs:
        if edge.role == "artifact.input_bindings_ref":
            if artifact_ref_identity_key(
                ArtifactRef(
                    artifact_id=edge.artifact_id,
                    kind="foundry.input_bindings",
                    media_type="application/json",
                    manifest_profile_sha256=edge.manifest_profile_sha256,
                )
            ) != artifact_ref_identity_key(build.input_bindings_ref):
                raise WorldModelRecordError("model_state_rebinding_old_bindings_edge_mismatch")
            report_inputs.append(
                input_ref_from_artifact_ref(
                    selected_bindings_ref,
                    role="artifact.input_bindings_ref",
                )
            )
            replaced_report_bindings += 1
        elif edge.role == "artifact.bound_state_snapshot_ref":
            if artifact_ref_identity_key(
                ArtifactRef(
                    artifact_id=edge.artifact_id,
                    kind="foundry.state_snapshot",
                    media_type="application/json",
                    manifest_profile_sha256=edge.manifest_profile_sha256,
                )
            ) != artifact_ref_identity_key(old_snapshot_ref):
                raise WorldModelRecordError("model_state_rebinding_old_report_snapshot_mismatch")
            report_inputs.append(
                input_ref_from_artifact_ref(
                    new_snapshot_ref,
                    role="artifact.bound_state_snapshot_ref",
                )
            )
            replaced_report_state += 1
        else:
            report_inputs.append(edge)
    if replaced_report_bindings != 1 or replaced_report_state != 1:
        raise WorldModelRecordError("model_state_rebinding_report_lineage_incomplete")
    new_report_ref = store.put_json(
        report_payload,
        PutOptions(
            kind="foundry.input_binding_report",
            media_type="application/json",
            schema=old_report_manifest.artifact_schema,
            inputs=report_inputs,
        ),
        return_selected_profile=True,
    )
    selected_report_ref = FoundryInputBindingReportRef.model_validate(
        new_report_ref.model_dump(mode="python")
    )
    return replace(
        build,
        input_bindings_ref=selected_bindings_ref,
        input_binding_report_ref=selected_report_ref,
        bound_state_snapshot_ref=new_snapshot_ref,
    )


def _normalize_skg_snapshot_ref(raw_ref: str) -> str:
    try:
        parsed = _parse_skg_snapshot_ref(raw_ref)
    except WorldModelRecordError:
        return raw_ref
    return f"duckdb://{parsed.db_path.name}#v{parsed.version_id}"
