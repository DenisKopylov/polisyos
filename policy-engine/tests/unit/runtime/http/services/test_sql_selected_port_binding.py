"""Exercise the real graph-to-model input port lookup with typed contracts."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.contracts.foundry import ProgramGraph, ProgramNode
from polisyos.core.contracts.method_input import RegistrySlotInputPortSource
from polisyos.core.contracts.model_input_requirements import (
    ModelInputPhysicalEncoding,
    ModelInputPort,
    ModelInputScope,
)
from polisyos.core.contracts.variable_binding import (
    MeasurementBindingProfileRef,
    VariableRepresentationRef,
    VariableSemanticDefinitionRef,
)
from polisyos.runtime.http.services.debug_registered_sql import (
    _selected_sql_method_inputs,
)


def _model_port(port_id: str, slot_id: str) -> ModelInputPort:
    """Build one valid keyed initial-state port with selected source refs."""
    profile = "sha256:" + "c" * 64
    suffix = "a" if port_id == "baseline" else "b"
    return ModelInputPort(
        port_id=port_id,
        slot_id=slot_id,
        state_path=f"agents.{slot_id}",
        unit_id="usd",
        purpose="initial_state",
        semantic_definition_ref=VariableSemanticDefinitionRef(
            artifact_id="sha256:" + suffix * 64,
            manifest_profile_sha256=profile,
        ),
        representation_ref=VariableRepresentationRef(
            artifact_id="sha256:" + "d" * 64,
            manifest_profile_sha256=profile,
        ),
        binding_profile_ref=MeasurementBindingProfileRef(
            artifact_id="sha256:" + "e" * 64,
            manifest_profile_sha256=profile,
        ),
        scope=ModelInputScope(
            population_ref="population:fixture",
            geography_ref="geography:fixture",
            jurisdiction_ref="jurisdiction:fixture",
            period_start=date(2024, 1, 1),
            period_end=date(2024, 12, 31),
            time_role="observation_time",
        ),
        physical_encoding=ModelInputPhysicalEncoding(
            shape=(3,), dtype="float32", max_absolute_error=Decimal("0")
        ),
    )


def _graph(slot_for_baseline: str, slot_for_scenario: str) -> ProgramGraph:
    """Build a valid v0.3 graph using genuine method-input source DTOs."""

    def source(slot_id: str) -> RegistrySlotInputPortSource:
        return RegistrySlotInputPortSource(source_kind="registry_slot", slot_id=slot_id)

    return ProgramGraph(
        schema_version="0.3",
        ir_ref=ArtifactRef(
            artifact_id="sha256:" + "1" * 64,
            kind="ir.trinity_bundle",
            media_type="application/json",
        ),
        nodes=[
            ProgramNode(
                node_id="selected_method",
                node_kind="method",
                method_fqn="fixture.method",
                inputs=sorted({slot_for_baseline, slot_for_scenario}),
                input_ports={
                    "baseline": source(slot_for_baseline),
                    "scenario": source(slot_for_scenario),
                },
            )
        ],
        entrypoints=["selected_method"],
    )


def test_selected_keyed_method_inputs_match_model_ports_to_registry_slots() -> None:
    graph = _graph("baseline", "scenario")
    ports = {
        "baseline": _model_port("baseline", "baseline"),
        "scenario": _model_port("scenario", "scenario"),
    }

    assert _selected_sql_method_inputs(graph, "selected_method", ports) == {
        "baseline": "baseline",
        "scenario": "scenario",
    }


def test_selected_keyed_method_inputs_report_a_complete_valid_swap() -> None:
    graph = _graph("scenario", "baseline")
    ports = {
        "baseline": _model_port("baseline", "baseline"),
        "scenario": _model_port("scenario", "scenario"),
    }

    assert _selected_sql_method_inputs(graph, "selected_method", ports) == {
        "baseline": "scenario",
        "scenario": "baseline",
    }


def test_selected_keyed_method_inputs_refuse_two_inputs_selecting_one_slot() -> None:
    graph = _graph("baseline", "baseline")
    ports = {
        "baseline": _model_port("baseline", "baseline"),
        "scenario": _model_port("scenario", "scenario"),
    }

    with pytest.raises(ValueError, match="registered_sql_state_vector_graph_binding_mismatch"):
        _selected_sql_method_inputs(graph, "selected_method", ports)
