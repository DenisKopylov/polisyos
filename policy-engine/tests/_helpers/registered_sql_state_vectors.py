"""Typed candidate fixture for keyed registered-SQL state vectors."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from polisyos.core.artifacts import (
    ArtifactRef,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.entity_axis import EntityAxisMemberId
from polisyos.core.contracts.model_input_requirements import (
    ModelInputPhysicalEncoding,
    ModelInputPort,
    ModelInputPortDeclaration,
    persist_model_input_port_declaration,
)
from polisyos.core.contracts.variable_binding import (
    MeasurementAxis,
    MeasurementBindingProfile,
    MeasurementBindingProfileRef,
    ModelInputScope,
    VariableRepresentation,
    VariableRepresentationRef,
    variable_representation_manifest_inputs,
)
from polisyos.foundry.data_plane.bindings import load_registry_bundle_content
from polisyos.foundry.data_plane.entity_axis import build_caller_declared_entity_axis
from polisyos.ir.kernel.time_semantics import TimeSemantics
from polisyos.ir.model_layer.model_spec import ModelInputPortDeclarationRef
from polisyos.ir.model_layer.types import TimeFrequency
from polisyos.ir.trinity import persist_trinity_bundle_artifact
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    persist_policy_candidate_schema,
)
from tests._helpers.artifacts import (
    make_variable_semantic_definition,
    put_selected_variable_contract,
)
from tests._helpers.selected_method_entity_vector import vector_read_limits


def prepare_registered_sql_state_vector_candidate(
    store: FileSystemCAS,
    candidate: PolicyCandidateSchema,
    *,
    registry_bundle_ref: ArtifactRef,
    data_snapshot_ref: ArtifactRef,
    member_ids: tuple[int, ...],
) -> tuple[ArtifactRef, ArtifactRef, ArtifactRef, ArtifactRef]:
    """Bind model state paths to one candidate-only, caller-asserted axis."""
    if not member_ids or any(type(member_id) is not int for member_id in member_ids):
        raise ValueError("registered_sql_state_vector_fixture_axis_invalid")
    model_spec = candidate.trinity_bundle.model_spec
    axis = build_caller_declared_entity_axis(
        store=store,
        namespace=f"candidate:{model_spec.model_id}:sql-state-vectors",
        revision=f"{model_spec.model_id}:sql-state-vectors-v1",
        member_ids=tuple(EntityAxisMemberId(kind="integer", value=value) for value in member_ids),
        limits=vector_read_limits(),
    )
    registry = load_registry_bundle_content(store, registry_bundle_ref)
    population_ref = f"population:{candidate.target_population.population_id}"
    scope = ModelInputScope(
        population_ref=population_ref,
        geography_ref="geography:fixture",
        jurisdiction_ref="jurisdiction:fixture",
        period_start=date(2024, 1, 1),
        period_end=date(2024, 12, 31),
        time_role="observation_time",
        period_basis="calendar_year",
    )
    profile = MeasurementBindingProfile(
        profile_id="candidate.ex_ante_entity_amount_usd",
        revision="1",
        required_axes=(
            MeasurementAxis.QUANTITY_KIND,
            MeasurementAxis.MEASURE_FORM,
            MeasurementAxis.UNIT_ID,
            MeasurementAxis.SCALE_TO_UNIT,
            MeasurementAxis.TIME_SUPPORT,
            MeasurementAxis.TEMPORAL_GRANULARITY,
            MeasurementAxis.AGGREGATION,
            MeasurementAxis.GRAIN,
            MeasurementAxis.POPULATION_REF,
        ),
    )
    profile_ref = MeasurementBindingProfileRef.model_validate(
        put_selected_variable_contract(store, profile).model_dump(mode="python")
    )
    expected_paths = {"baseline": "agents.income", "scenario": "agents.reported_income"}
    ports: list[ModelInputPort] = []
    for port_id, state_path in expected_paths.items():
        slot = registry.slot_registry.slots.get(port_id)
        if (
            slot is None
            or slot.state_path != state_path
            or slot.shape != ["n_agents"]
            or slot.unit is None
            or slot.unit.unit_id != "usd"
        ):
            raise ValueError("registered_sql_state_vector_fixture_slot_mismatch")
        definition_ref, _ = make_variable_semantic_definition(
            store, f"registered_sql_{port_id}_annual_income"
        )
        representation = VariableRepresentation(
            representation_id=f"candidate.registered_sql.{port_id}.annual_income.usd",
            revision="1",
            semantic_definition_ref=definition_ref,
            quantity_kind="flow",
            measure_form="absolute",
            unit_id="usd",
            scale_to_unit=Decimal(1),
            time_support="period_total",
            temporal_granularity="annual",
            aggregation="identity",
            grain=("entity",),
            population_ref=population_ref,
        )
        representation_ref = VariableRepresentationRef.model_validate(
            put_selected_variable_contract(
                store,
                representation,
                inputs=variable_representation_manifest_inputs(representation),
            ).model_dump(mode="python")
        )
        ports.append(
            ModelInputPort(
                port_id=port_id,
                slot_id=port_id,
                carrier="state_path",
                state_path=state_path,
                unit_id="usd",
                purpose="initial_state",
                semantic_definition_ref=definition_ref,
                representation_ref=representation_ref,
                binding_profile_ref=profile_ref,
                scope=scope,
                entity_axis_ref=axis.ref,
                physical_encoding=ModelInputPhysicalEncoding(
                    shape=(len(member_ids),),
                    dtype=slot.dtype,
                    max_absolute_error=Decimal(0),
                ),
            )
        )
    declaration_ref = persist_model_input_port_declaration(
        store, ModelInputPortDeclaration(schema_version="1.3", ports=tuple(ports))
    )
    trinity = candidate.trinity_bundle.model_copy(
        update={
            "model_spec": model_spec.model_copy(
                update={
                    "schema_version": "1.1",
                    "data_snapshot_ref": str(data_snapshot_ref.artifact_id),
                    "time_semantics": TimeSemantics(
                        frequency=TimeFrequency.YEAR,
                        start_date="2024-01-01",
                        step_count=1,
                    ),
                    "model_input_port_declaration_ref": ModelInputPortDeclarationRef.model_validate(
                        declaration_ref.model_dump(mode="python")
                    ),
                }
            )
        }
    )
    candidate_ref = persist_policy_candidate_schema(
        store,
        candidate.model_copy(update={"trinity_bundle": trinity}),
        inputs=[
            input_ref_from_artifact_ref(data_snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(registry_bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    trinity_ref = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        trinity,
        inputs=[
            input_ref_from_artifact_ref(candidate_ref, role="policy_candidate"),
            input_ref_from_artifact_ref(declaration_ref, role="model_input_port_declaration"),
        ],
    )
    return candidate_ref, trinity_ref, declaration_ref, axis.ref
