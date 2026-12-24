"""Selected candidate vectors for the public Ex-Ante method path."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.entity_axis import SelectedEntityVectorSourceDescriptor
from polisyos.core.contracts.model_input_period_steps import ModelInputPeriodStepProfile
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
    SelectedEntityVectorSourceMeaning,
    SelectedVariableBindingRef,
    VariableRepresentation,
    VariableRepresentationRef,
    variable_representation_manifest_inputs,
)
from polisyos.foundry.data_plane.entity_axis import build_selected_source_entity_axis
from polisyos.ir.model_layer.model_spec import ModelInputPortDeclarationRef
from tests._helpers.artifacts import (
    make_variable_semantic_definition as _definition,
)
from tests._helpers.artifacts import (
    put_selected_variable_contract as _put_contract,
)
from tests._helpers.selected_method_entity_vector import vector_read_limits


@dataclass(frozen=True)
class SelectedExAnteMethodInputs:
    """Typed baseline and scenario ports with their exact selected source views."""

    declaration_ref: ModelInputPortDeclarationRef
    ports: tuple[ModelInputPort, ModelInputPort]
    source_meanings: tuple[tuple[str, SelectedEntityVectorSourceMeaning], ...]


def prepare_selected_ex_ante_method_inputs(
    store: FileSystemCAS,
    *,
    registry_bundle_ref: ArtifactRef,
    source_view_ref: ArtifactRef,
    member_count: int,
    year: int = 2024,
    population_ref: str = "population:captured_model_input_rows",
) -> SelectedExAnteMethodInputs:
    """Declare the two independently selected entity-vector method inputs.

    The source is a bounded test JSON view with parallel ``members``,
    ``baseline``, and ``scenario`` arrays. This helper records candidate
    meaning and scope declarations only; the production vector-input producer
    and Foundry independently replay each selected port before dispatch.
    """
    if member_count < 1:
        raise ValueError("selected_ex_ante_method_member_count_invalid")
    axis = build_selected_source_entity_axis(
        store=store,
        source_view_ref=source_view_ref,
        namespace="candidate-ex-ante-selected-view",
        member_values_pointer="/members",
        limits=vector_read_limits(),
    )
    scope = ModelInputScope(
        population_ref=population_ref,
        geography_ref="geography:fixture",
        jurisdiction_ref="jurisdiction:fixture",
        period_start=date(year, 1, 1),
        period_end=date(year, 12, 31),
        time_role="observation_time",
        period_basis="calendar_year",
    )
    profile = MeasurementBindingProfile(
        profile_id="candidate.ex_ante_entity_amount",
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
        _put_contract(store, profile).model_dump(mode="python")
    )
    selected_ports: list[ModelInputPort] = []
    source_meanings: list[tuple[str, SelectedEntityVectorSourceMeaning]] = []
    for port_id in ("baseline", "scenario"):
        definition_ref, _ = _definition(store, f"ex_ante_{port_id}_amount")
        representation = VariableRepresentation(
            representation_id=f"candidate.ex_ante.{port_id}.amount",
            revision="1",
            semantic_definition_ref=definition_ref,
            quantity_kind="flow",
            measure_form="absolute",
            unit_id="amount",
            scale_to_unit=Decimal(1),
            time_support="period_total",
            temporal_granularity="annual",
            aggregation="identity",
            grain=("entity",),
            population_ref=population_ref,
        )
        representation_ref = VariableRepresentationRef.model_validate(
            _put_contract(
                store,
                representation,
                inputs=variable_representation_manifest_inputs(representation),
            ).model_dump(mode="python")
        )
        port = ModelInputPort(
            port_id=port_id,
            slot_id=port_id,
            carrier="method_input",
            unit_id="amount",
            purpose="simulation_input",
            semantic_definition_ref=definition_ref,
            representation_ref=representation_ref,
            binding_profile_ref=profile_ref,
            scope=scope,
            entity_axis_ref=axis.ref,
            period_step_profile=ModelInputPeriodStepProfile(),
            physical_encoding=ModelInputPhysicalEncoding(
                dtype="float64",
                shape=(member_count,),
                max_absolute_error=Decimal(0),
            ),
        )
        selected_ports.append(port)
        source_meanings.append(
            (
                port_id,
                SelectedEntityVectorSourceMeaning(
                    source_descriptor=SelectedEntityVectorSourceDescriptor(
                        source_view_ref=source_view_ref,
                        member_ids_pointer="/members",
                        values_pointer=f"/candidate_vectors/{port_id}",
                    ),
                    source_definition_ref=definition_ref,
                    source_representation_ref=representation_ref,
                    source_registry_bundle_ref=SelectedVariableBindingRef.model_validate(
                        registry_bundle_ref.model_dump(mode="python")
                    ),
                    source_scope=scope,
                ),
            )
        )
    declaration_ref = persist_model_input_port_declaration(
        store,
        ModelInputPortDeclaration(schema_version="1.2", ports=tuple(selected_ports)),
    )
    return SelectedExAnteMethodInputs(
        declaration_ref=ModelInputPortDeclarationRef.model_validate(
            declaration_ref.model_dump(mode="python")
        ),
        ports=(selected_ports[0], selected_ports[1]),
        source_meanings=(source_meanings[0], source_meanings[1]),
    )
