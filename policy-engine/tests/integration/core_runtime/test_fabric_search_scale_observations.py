"""Bind exact retained Fabric stock observations to a candidate scale search."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.contracts.entity_axis import (
    EntityAxisMemberId,
    SelectedEntityAxis,
    entity_axis_digest,
    entity_axis_membership_digest,
)
from polisyos.core.contracts.model_input_requirements import (
    ModelInputPhysicalEncoding,
    ModelInputPort,
    ModelInputPortDeclaration,
    load_model_input_port_declaration,
    persist_model_input_port_declaration,
)
from polisyos.core.contracts.variable_binding import (
    FabricMeasurementOccurrence,
    ScopedMeasurementOccurrenceRef,
    load_scoped_measurement_occurrence,
)
from polisyos.data_forge.domains.catalog.knowledge.types import CatalogFetchBinding
from polisyos.data_forge.read_api import catalog
from polisyos.ir.analytics.ncm import ExogenousSpec, NCMSpec, StructuralEquation, persist_ncm_spec
from polisyos.runtime.quality.search_scale import (
    ScaleObservation,
    ScaleOutcomePoint,
    ScaleProfile,
    ScaleProposal,
    SearchScaleRequest,
    bind_scale_observations,
    execute_search_scale,
    read_search_scale,
)
from polisyos.scientist.policy_design import FiniteProgramBudget
from tests.integration.core_runtime import test_fabric_semantic_model_input as fabric_fixture

_STOCK = "balance"
_LEVER = "transfer"
_FIXED_REPORT = "reported_total"
_PROPOSALS = (
    ScaleProposal(label="small", do={_LEVER: 1.0}, resource_units=1),
    ScaleProposal(label="large", do={_LEVER: 2.0}, resource_units=2),
)


def _ncm(
    store: FileSystemCAS,
    snapshot_ref: ArtifactRef,
    *,
    separate_report: bool = False,
    framing_ref: ArtifactRef | None = None,
    ports_ref: ArtifactRef | None = None,
) -> ArtifactRef:
    """Declare how the transfer changes the balance relative to its observed level."""
    node = _FIXED_REPORT if separate_report else _STOCK
    nodes = (_STOCK, _LEVER, _FIXED_REPORT) if separate_report else (_STOCK, _LEVER)
    selected = persist_ncm_spec(
        ensure_ir_artifact_store(store),
        NCMSpec(
            endogenous_vars=list(nodes),
            exogenous_specs=[
                ExogenousSpec(variable=f"u_{node}", associated_endogenous=node) for node in nodes
            ],
            structural_equations=[
                *(
                    [
                        StructuralEquation(
                            variable=_STOCK,
                            parents=[],
                            exogenous="u_balance",
                            equation_type="linear",
                            equation_params={"coefficients": {}},
                        )
                    ]
                    if separate_report
                    else []
                ),
                StructuralEquation(
                    variable=_LEVER,
                    parents=[],
                    exogenous=f"u_{_LEVER}",
                    equation_type="linear",
                    equation_params={"coefficients": {}},
                ),
                StructuralEquation(
                    variable=node,
                    parents=[_STOCK, _LEVER] if separate_report else [_LEVER],
                    exogenous=f"u_{node}",
                    equation_type="linear",
                    equation_params={
                        "coefficients": {_STOCK: 1.0, _LEVER: 1.0}
                        if separate_report
                        else {_LEVER: 1.0}
                    },
                ),
            ],
            independence_model="dag_markov",
            fit_method="symbolic_controlled_local",
        ),
        inputs=(
            input_ref_from_artifact_ref(snapshot_ref, role="fabric_stock_snapshot"),
            *(
                (input_ref_from_artifact_ref(framing_ref, role="frame_0"),)
                if framing_ref is not None
                else ()
            ),
            *(
                (input_ref_from_artifact_ref(ports_ref, role="model_input_ports"),)
                if ports_ref is not None
                else ()
            ),
        ),
    )
    return ArtifactRef.model_validate(selected.model_dump(mode="python"))


def _scale_ports(
    store: FileSystemCAS,
    port: ModelInputPort,
    *,
    variable: str = _STOCK,
) -> ArtifactRef:
    """Persist the exact model-owned scalar input contract used by a search."""
    declaration = ModelInputPortDeclaration(
        schema_version="1.2",
        ports=(
            ModelInputPort(
                port_id=port.port_id,
                slot_id=variable,
                carrier="method_input",
                state_path=None,
                unit_id=port.unit_id,
                purpose="simulation_input",
                semantic_definition_ref=port.semantic_definition_ref,
                representation_ref=port.representation_ref,
                binding_profile_ref=port.binding_profile_ref,
                scope=port.scope,
                physical_encoding=ModelInputPhysicalEncoding(
                    shape=(),
                    dtype="float64",
                    max_absolute_error=Decimal("0"),
                ),
            ),
        ),
    )
    selected = persist_model_input_port_declaration(store, declaration)
    return ArtifactRef.model_validate(selected.model_dump(mode="python"))


def _unbound_profile(model_ref: ArtifactRef) -> ScaleProfile:
    """Keep the observation target out of the unverified assumption vector."""
    return ScaleProfile(
        world_scope="controlled treasury scenario",
        model_ref=model_ref,
        known_at=datetime(2099, 1, 1, tzinfo=UTC),
        evidence={_LEVER: 0.0},
        outcome_path=(ScaleOutcomePoint(period=1, overall=_STOCK, protected=_STOCK),),
        protected_minimum=9.0,
        seed=23,
        budget=FiniteProgramBudget(
            joint_trials=2,
            work_units=4,
            protected_trials=2,
            wall_seconds=480,
        ),
        tariff_microcredits_per_attempt=1,
    )


def _capture(
    tmp_path: Path,
    store: FileSystemCAS,
    monkeypatch: pytest.MonkeyPatch,
    *,
    opening_balance: float,
) -> tuple[
    ArtifactRef,
    object,
    ScopedMeasurementOccurrenceRef,
    FabricMeasurementOccurrence,
    object,
]:
    """Capture one local source version and materialize its exact 2022 cell."""
    source = fabric_fixture._FileMeasurement(
        "opening-stock-fixture", "value", opening_balance, 47.0, "*"
    )
    monkeypatch.setattr(fabric_fixture, "_OPENING_STOCK", source)
    capture_root = tmp_path / f"capture-{opening_balance:g}"
    capture_root.mkdir()
    snapshot_ref, registry = fabric_fixture._new_snapshot(
        capture_root, store, monkeypatch, [], selected_source=source
    )
    declaration_ref = fabric_fixture._port_declaration(store)
    declaration = load_model_input_port_declaration(store, declaration_ref)
    (port,) = declaration.ports
    occurrence_ref = catalog.materialize_fabric_measurement_occurrence(
        store,
        data_snapshot_ref=snapshot_ref,
        row_index=0,
        source_definition_ref=port.semantic_definition_ref,
        source_representation_ref=port.representation_ref,
        source_scope=port.scope,
        registry=registry,
    )
    occurrence = load_scoped_measurement_occurrence(store, occurrence_ref)
    assert isinstance(occurrence, FabricMeasurementOccurrence)
    return snapshot_ref, port, occurrence_ref, occurrence, registry


def _bind_and_run(
    store: FileSystemCAS,
    *,
    snapshot_ref: ArtifactRef,
    port,
    occurrence_ref: ScopedMeasurementOccurrenceRef,
) -> tuple[SearchScaleRequest, ArtifactRef]:
    """Bind a captured scalar, then run one bounded native scale search."""
    model_ref = _ncm(store, snapshot_ref)
    manifest = store.get_manifest(model_ref)
    assert len(manifest.inputs) == 1
    assert manifest.inputs[0].artifact_id == snapshot_ref.artifact_id
    binding = ScaleObservation(
        variable=_STOCK,
        occurrence_ref=occurrence_ref,
        semantic_definition_ref=port.semantic_definition_ref,
        representation_ref=port.representation_ref,
        scope=port.scope,
        unit_id=port.unit_id,
    )
    profile = bind_scale_observations(
        store,
        _unbound_profile(model_ref),
        observations=(binding,),
    )
    assert _STOCK not in _unbound_profile(model_ref).evidence
    assert profile.evidence[_STOCK] == float(
        load_scoped_measurement_occurrence(store, occurrence_ref).canonical_value
    )
    request = SearchScaleRequest(profile=profile, proposals=_PROPOSALS)
    return request, execute_search_scale(store, request)


def _traces(store: FileSystemCAS, result_ref: ArtifactRef) -> dict[float, tuple[object, ...]]:
    """Expose selected native values by the intervention that produced them."""
    reader = read_search_scale(store, result_ref)
    traces: dict[float, tuple[object, ...]] = {}
    for ref in reader.terminal_results.values():
        payload = load_core_json_artifact(store, ref)
        traces[payload["do"][_LEVER]] = tuple(tuple(row) for row in payload["values"])
    return traces


def _scale_observation(
    port: ModelInputPort, occurrence_ref: ScopedMeasurementOccurrenceRef
) -> ScaleObservation:
    return ScaleObservation(
        variable=_STOCK,
        occurrence_ref=occurrence_ref,
        semantic_definition_ref=port.semantic_definition_ref,
        representation_ref=port.representation_ref,
        scope=port.scope,
        unit_id=port.unit_id,
    )


def _persist_scale_port(store: FileSystemCAS, port: ModelInputPort) -> ArtifactRef:
    selected = persist_model_input_port_declaration(
        store,
        ModelInputPortDeclaration(schema_version="1.2", ports=(port,)),
    )
    return ArtifactRef.model_validate(selected.model_dump(mode="python"))


def _two_member_axis(store: FileSystemCAS) -> ArtifactRef:
    members = (
        EntityAxisMemberId(kind="string", value="cell-a"),
        EntityAxisMemberId(kind="string", value="cell-b"),
    )
    axis_values: dict[str, object] = {
        "identity_basis": "caller_declared_model_axis",
        "namespace": "tests.scale.entity",
        "source_view_ref": None,
        "model_revision": "fixture-v1",
        "member_values_pointer": None,
        "membership_provenance": "consumer_asserted",
        "model_selection_status": "not_established",
        "members": members,
        "cardinality": len(members),
    }
    axis = SelectedEntityAxis.model_validate(
        {
            "schema_version": "polisyos.core.selected_entity_axis.v2",
            **axis_values,
            "membership_sha256": entity_axis_membership_digest(members),
            "axis_sha256": entity_axis_digest(**axis_values),
        }
    )
    selected = store.put_json(
        axis,
        PutOptions(
            kind=SelectedEntityAxis.ARTIFACT_KIND,
            media_type=SelectedEntityAxis.ARTIFACT_MEDIA_TYPE,
            schema=SelectedEntityAxis.ARTIFACT_SCHEMA,
        ),
        return_selected_profile=True,
    )
    return ArtifactRef.model_validate(selected.model_dump(mode="python"))


def test_search_scale_consumes_and_replays_selected_model_input_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    with fabric_fixture.tenant_scope(
        None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL
    ):
        snapshot_ref, port, occurrence_ref, _occurrence, _registry = _capture(
            tmp_path, store, monkeypatch, opening_balance=7.0
        )
        ports_ref = _scale_ports(store, port)
        model_ref = _ncm(store, snapshot_ref, ports_ref=ports_ref)
        model_inputs = store.get_manifest(model_ref).inputs
        port_inputs = tuple(row for row in model_inputs if row.role == "model_input_ports")
        assert port_inputs == (input_ref_from_artifact_ref(ports_ref, role="model_input_ports"),)
        assert ports_ref.manifest_profile_sha256 is not None

        profile = bind_scale_observations(
            store,
            _unbound_profile(model_ref),
            observations=(_scale_observation(port, occurrence_ref),),
        )
        result_ref = execute_search_scale(
            store, SearchScaleRequest(profile=profile, proposals=_PROPOSALS)
        )
        fresh = FileSystemCAS.open_existing_read_only(store.root)
        result = read_search_scale(fresh, result_ref)
        assert result.status == "complete"
        assert result.authority == "candidate_only"
        assert result.profile is not None
        assert result.profile.model_ref == model_ref
        assert result.profile.evidence[_STOCK] == 7.0
        assert _traces(fresh, result_ref) == {1.0: ((8.0, 8.0),), 2.0: ((9.0, 9.0),)}

        store._paths(ports_ref.artifact_id)[0].unlink()
        refused = read_search_scale(fresh, result_ref)
        assert refused.status == "unreconciled"
        assert refused.authority == "candidate_only"
        assert refused.counts is None
        assert refused.terminal_results == {}
        assert refused.frontier == ()


def test_search_scale_rejects_a_model_input_port_relabelled_as_the_intervention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    with fabric_fixture.tenant_scope(
        None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL
    ):
        snapshot_ref, port, occurrence_ref, _occurrence, _registry = _capture(
            tmp_path, store, monkeypatch, opening_balance=7.0
        )
        expected_model = _ncm(store, snapshot_ref, ports_ref=_scale_ports(store, port))
        relabelled_model = _ncm(
            store, snapshot_ref, ports_ref=_scale_ports(store, port, variable=_LEVER)
        )
        assert relabelled_model.artifact_id == expected_model.artifact_id
        assert relabelled_model.manifest_profile_sha256 != expected_model.manifest_profile_sha256

        with pytest.raises(ValueError, match=r"^scale_observation_port_set_mismatch$"):
            bind_scale_observations(
                store,
                _unbound_profile(relabelled_model),
                observations=(_scale_observation(port, occurrence_ref),),
            )


def test_search_scale_rejects_model_input_port_scope_and_unit_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    with fabric_fixture.tenant_scope(
        None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL
    ):
        snapshot_ref, port, occurrence_ref, _occurrence, _registry = _capture(
            tmp_path, store, monkeypatch, opening_balance=7.0
        )
        changed_ports = (
            port.model_copy(update={"unit_id": "usd_cents"}),
            port.model_copy(
                update={
                    "scope": port.scope.model_copy(
                        update={"period_end": port.scope.period_end.replace(year=2023)}
                    )
                }
            ),
        )
        for changed_port in changed_ports:
            model_ref = _ncm(
                store,
                snapshot_ref,
                ports_ref=_scale_ports(store, changed_port),
            )
            with pytest.raises(ValueError, match=r"^scale_observation_port_semantics_mismatch$"):
                bind_scale_observations(
                    store,
                    _unbound_profile(model_ref),
                    observations=(_scale_observation(port, occurrence_ref),),
                )


@pytest.mark.parametrize("unsupported_shape", [False, True])
def test_search_scale_refuses_unsupported_model_input_port_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unsupported_shape: bool,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    with fabric_fixture.tenant_scope(
        None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL
    ):
        snapshot_ref, port, occurrence_ref, _occurrence, _registry = _capture(
            tmp_path, store, monkeypatch, opening_balance=7.0
        )
        if unsupported_shape:
            declared_port = ModelInputPort.model_validate(
                {
                    **port.model_dump(mode="python"),
                    "slot_id": _STOCK,
                    "carrier": "method_input",
                    "state_path": None,
                    "purpose": "simulation_input",
                    "physical_encoding": ModelInputPhysicalEncoding(
                        shape=(2,), dtype="float64", max_absolute_error=Decimal("0")
                    ),
                    "entity_axis_ref": _two_member_axis(store),
                }
            )
        else:
            declared_port = ModelInputPort.model_validate(
                {
                    **port.model_dump(mode="python"),
                    "slot_id": _STOCK,
                    "carrier": "state_path",
                    "state_path": "government_balance",
                    "purpose": "initial_state",
                    "physical_encoding": ModelInputPhysicalEncoding(
                        shape=(), dtype="float64", max_absolute_error=Decimal("0")
                    ),
                    "entity_axis_ref": None,
                }
            )
        ports_ref = _persist_scale_port(store, declared_port)
        model_ref = _ncm(store, snapshot_ref, ports_ref=ports_ref)

        with pytest.raises(ValueError, match=r"^scale_observation_port_carrier_unsupported$"):
            bind_scale_observations(
                store,
                _unbound_profile(model_ref),
                observations=(_scale_observation(port, occurrence_ref),),
            )


def test_fabric_stock_observation_changes_scale_search_and_withholds_lost_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    with fabric_fixture.tenant_scope(
        None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL
    ):
        with monkeypatch.context() as first_capture:
            first_snapshot, first_port, first_occurrence_ref, first_occurrence, first_registry = (
                _capture(tmp_path, store, first_capture, opening_balance=7.0)
            )
        second_snapshot, second_port, second_occurrence_ref, second_occurrence, _ = _capture(
            tmp_path, store, monkeypatch, opening_balance=9.0
        )

        assert (
            first_occurrence.source_selection.snapshot_ref.artifact_id == first_snapshot.artifact_id
        )
        assert (
            second_occurrence.source_selection.snapshot_ref.artifact_id
            == second_snapshot.artifact_id
        )
        assert first_snapshot.artifact_id != second_snapshot.artifact_id
        assert first_occurrence.source_selection.payload_ref.artifact_id != (
            second_occurrence.source_selection.payload_ref.artifact_id
        )
        first_catalog_binding = CatalogFetchBinding.model_validate(
            load_core_json_artifact(store, first_occurrence.source_selection.catalog_binding_ref)
        )
        second_catalog_binding = CatalogFetchBinding.model_validate(
            load_core_json_artifact(store, second_occurrence.source_selection.catalog_binding_ref)
        )
        assert (
            first_catalog_binding.target.catalog_dataset_id
            == second_catalog_binding.target.catalog_dataset_id
            == "opening-stock-fixture"
        )
        assert first_catalog_binding.target.profile_id == second_catalog_binding.target.profile_id
        assert (
            first_catalog_binding.metric_id
            == second_catalog_binding.metric_id
            == (fabric_fixture.METRIC)
        )
        assert first_catalog_binding.target.request_dataset_id != (
            second_catalog_binding.target.request_dataset_id
        )
        assert first_occurrence.source_selection.row.index == 0
        assert first_occurrence.source_selection.row.value_field == "value"
        assert first_occurrence.source_selection.canonical_variable == fabric_fixture.METRIC
        assert first_occurrence.source_selection.canonical_unit == first_port.unit_id == "usd"
        assert first_occurrence.source_selection.source_scope == first_port.scope
        assert first_occurrence.raw_values == ("7.0",)
        assert first_occurrence.canonical_value == "7.0"
        assert first_occurrence.aggregation_method == "identity"

        first_request, first_result = _bind_and_run(
            store,
            snapshot_ref=first_snapshot,
            port=first_port,
            occurrence_ref=first_occurrence_ref,
        )
        second_request, second_result = _bind_and_run(
            store,
            snapshot_ref=second_snapshot,
            port=second_port,
            occurrence_ref=second_occurrence_ref,
        )
        first = read_search_scale(store, first_result)
        second = read_search_scale(store, second_result)
        assert first.status == second.status == "complete"
        assert first.authority == second.authority == "candidate_only"
        assert first.counts is not None and first.counts.physical_attempts == 2
        assert second.counts is not None and second.counts.physical_attempts == 2
        assert first.profile is not None and second.profile is not None
        assert first.profile.observations[0].occurrence_ref == first_occurrence_ref
        assert second.profile.observations[0].occurrence_ref == second_occurrence_ref
        assert first.profile.observations[0].target_meaning == "consumer_asserted"
        assert first.profile.observations[0].source_currentness == "not_established"
        assert first.profile.observations[0].equation_derivation == "not_established"
        assert first.profile.observations[0].authority_purpose == "candidate_simulation_input_only"
        assert first.profile.evidence[_STOCK] == 7.0
        assert second.profile.evidence[_STOCK] == 9.0
        assert (
            first_request.profile.model_ref.artifact_id
            == second_request.profile.model_ref.artifact_id
        )
        assert (
            first_request.profile.model_ref.manifest_profile_sha256
            != second_request.profile.model_ref.manifest_profile_sha256
        )
        assert first_request.proposals == second_request.proposals == _PROPOSALS
        first_traces = _traces(store, first_result)
        second_traces = _traces(store, second_result)
        assert first_traces == {1.0: ((8.0, 8.0),), 2.0: ((9.0, 9.0),)}
        assert second_traces == {1.0: ((10.0, 10.0),), 2.0: ((11.0, 11.0),)}
        assert len(first.frontier) == 1
        assert len(second.frontier) == 2
        assert set(first.frontier) < set(second.frontier)
        assert load_core_json_artifact(store, first.terminal_results[first.frontier[0]])["do"] == {
            _LEVER: 2.0
        }

        # Conditioning a separate report on an independently fixed baseline
        # absorbs a stock change into the inferred residual of that equation.
        # It cannot be advertised as a report derived from the stock alone.
        for snapshot, factual in (
            (first_snapshot, first_request),
            (second_snapshot, second_request),
        ):
            other_model = _ncm(store, snapshot, separate_report=True)
            assumptions = _unbound_profile(other_model).model_copy(
                update={
                    "evidence": {_LEVER: 0.0, _FIXED_REPORT: 0.0},
                    "outcome_path": (
                        ScaleOutcomePoint(period=1, overall=_FIXED_REPORT, protected=_FIXED_REPORT),
                    ),
                }
            )
            conditioned = bind_scale_observations(
                store, assumptions, observations=factual.profile.observations
            )
            result = execute_search_scale(
                store, SearchScaleRequest(profile=conditioned, proposals=_PROPOSALS)
            )
            assert _traces(store, result) == {1.0: ((1.0, 1.0),), 2.0: ((2.0, 2.0),)}
            assert not read_search_scale(store, result).frontier

        with pytest.raises(ValueError, match="scale_observation_scope_mismatch"):
            bind_scale_observations(
                store,
                _unbound_profile(first_request.profile.model_ref),
                observations=second_request.profile.observations,
            )
        with pytest.raises(ValueError, match="scale_observation_not_yet_available"):
            bind_scale_observations(
                store,
                _unbound_profile(first_request.profile.model_ref).model_copy(
                    update={"known_at": datetime(2022, 6, 1, tzinfo=UTC)}
                ),
                observations=first_request.profile.observations,
            )
        with pytest.raises(ValueError, match="scale_observation_assumption_collision"):
            bind_scale_observations(
                store,
                _unbound_profile(first_request.profile.model_ref).model_copy(
                    update={"evidence": {_STOCK: 7.0, _LEVER: 0.0}}
                ),
                observations=first_request.profile.observations,
            )
        alias = first_request.profile.observations[0].model_copy(update={"variable": "same_cell"})
        with pytest.raises(ValueError, match="scale_observation_duplicate_cell"):
            bind_scale_observations(
                store,
                _unbound_profile(first_request.profile.model_ref),
                observations=(*first_request.profile.observations, alias),
            )

        with pytest.raises(ValueError):
            catalog.materialize_fabric_measurement_occurrence(
                store,
                data_snapshot_ref=first_snapshot,
                row_index=1,
                source_definition_ref=first_port.semantic_definition_ref,
                source_representation_ref=first_port.representation_ref,
                source_scope=first_port.scope,
                registry=first_registry,
            )

        base_profile = _unbound_profile(first_request.profile.model_ref)
        original_binding = first_request.profile.observations[0]
        for changed_binding in (
            original_binding.model_copy(update={"unit_id": "usd_cents"}),
            original_binding.model_copy(
                update={
                    "scope": original_binding.scope.model_copy(
                        update={"period_end": original_binding.scope.period_end.replace(year=2023)}
                    )
                }
            ),
        ):
            with pytest.raises(ValueError):
                bind_scale_observations(store, base_profile, observations=(changed_binding,))

        changed_value = first_request.profile.model_copy(
            update={"evidence": first_request.profile.evidence | {_STOCK: 8.0}}
        )
        with pytest.raises(ValueError, match="scale_observation_value_changed"):
            execute_search_scale(
                store,
                first_request.model_copy(update={"profile": changed_value}),
            )

        store._paths(first_occurrence_ref.artifact_id)[0].unlink()
        fresh = FileSystemCAS.open_existing_read_only(store.root)
        refused = read_search_scale(fresh, first_result)
        assert refused.status == "unreconciled"
        assert refused.authority == "candidate_only"
        assert refused.counts is None
        assert refused.terminal_results == {}
        assert refused.frontier == ()
        with pytest.raises(ValueError):
            execute_search_scale(fresh, first_request)
