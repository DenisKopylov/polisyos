"""Catalog correspondence requires exact meanings and selected evidence bytes."""

from __future__ import annotations

import hashlib
import json
import stat
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    CoreJsonReadLimits,
    artifact_manifest_profile_sha256,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo, artifact_ref_identity_key
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.contracts.entity_axis import (
    EntityAxisMemberId,
    SelectedEntityAxis,
    SelectedEntityVectorSourceDescriptor,
    entity_axis_digest,
    entity_axis_member_sort_key,
    entity_axis_membership_digest,
)
from polisyos.core.contracts.epoch import load_verified_epoch_statement
from polisyos.core.contracts.foundry import ExecPlanRef, ProgramGraphRef
from polisyos.core.contracts.model_input_requirements import (
    ModelInputPhysicalEncoding,
    ModelInputPort,
    ModelInputScope,
    ProgramGraphInputInterface,
    persist_program_graph_input_interface,
)
from polisyos.core.contracts.variable_binding import (
    MeasurementAxis,
    MeasurementBindingProfile,
    MeasurementBindingProfileRef,
    SelectedEntityVectorSourceMeaning,
    SelectedVariableBindingRef,
    VariableRepresentation,
    VariableRepresentationRef,
    VariableSemanticDefinition,
    VariableSemanticDefinitionRef,
    load_variable_representation,
    variable_representation_manifest_inputs,
)
from polisyos.data_forge.domains.catalog.knowledge.measurement_binding import (
    _AssessmentRefusal,
    _reopen_definition_evidence,
    _replay_entity_vector_source_layout,
    _source_selection_for_projection,
    assess_measurement_to_model_candidate,
    read_scoped_measurement_source_body,
)
from polisyos.foundry.data_plane.entity_axis import build_selected_source_entity_axis
from polisyos.runtime.quality.acquisition_executor import AdmissionPassport
from tests._helpers.semantic_epoch_native import make_native_multivariable_active_projections
from tests.unit.data_forge.domains.catalog.knowledge.test_acquisition_authority_model_input_discovery import (
    _put_semantic_definition,
)


def _definition(store: FileSystemCAS, namespace: str, stable_id: str, meaning: str):
    evidence = store.put_bytes(
        f"Test-owned meaning: {meaning}\n".encode(),
        PutOptions(kind="test.semantic_definition_evidence", media_type="text/plain"),
        return_selected_profile=True,
    )
    return _put_semantic_definition(
        store,
        VariableSemanticDefinition(
            namespace=namespace,
            stable_id=stable_id,
            revision="fixture-r1",
            meaning=meaning,
            definition_evidence_refs=(
                SelectedVariableBindingRef.model_validate(evidence.model_dump()),
            ),
        ),
    )


def _representation(
    store: FileSystemCAS,
    spec: tuple,
    *,
    methodology_ref: SelectedVariableBindingRef | None = None,
):
    representation_id, meaning_ref, numerator_ref, denominator_ref, quantity_kind = spec
    representation = VariableRepresentation(
        representation_id=representation_id,
        revision="fixture-r1",
        semantic_definition_ref=meaning_ref,
        quantity_kind=quantity_kind,
        measure_form="rate",
        unit_id="ratio",
        scale_to_unit=Decimal("1"),
        numerator_ref=numerator_ref,
        denominator_ref=denominator_ref,
        time_support="period_rate",
        temporal_granularity="annual",
        aggregation="mean",
        grain=("jurisdiction", "period"),
        population_ref="population:country",
        **(
            {
                "schema_version": "polisyos.catalog.variable_representation.v2",
                "methodology_ref": methodology_ref,
            }
            if methodology_ref is not None
            else {}
        ),
    )
    ref = store.put_json(
        representation,
        PutOptions(
            kind=representation.ARTIFACT_KIND,
            media_type=representation.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=representation.ARTIFACT_SCHEMA_NAME,
                version="2.0" if methodology_ref is not None else "1.0",
            ),
            inputs=list(variable_representation_manifest_inputs(representation)),
        ),
        return_selected_profile=True,
    )
    return VariableRepresentationRef.model_validate(ref.model_dump())


def _fixture_model_interface(
    store: FileSystemCAS,
    *,
    methodology_ref: SelectedVariableBindingRef | None = None,
) -> tuple[SelectedVariableBindingRef, dict[str, ArtifactRef]]:
    definitions = {
        key: _definition(store, namespace, stable_id, meaning)
        for key, namespace, stable_id, meaning in (
            ("tax_rate", "test.policy", "income_tax_rate", "Tax liability / taxable income."),
            ("tax_liability", "test.policy", "income_tax_liability", "Personal tax liability."),
            ("tax_base", "test.policy", "taxable_personal_income", "Taxable personal income."),
            ("balance_gdp", "test.fiscal", "balance_to_gdp", "Government fiscal balance / GDP."),
            ("balance", "test.fiscal", "government_balance_flow", "Government fiscal flow."),
            ("gdp", "test.economy", "nominal_gdp_flow", "Economy-wide nominal GDP flow."),
        )
    }
    representations = {
        key: _representation(store, spec, methodology_ref=methodology_ref)
        for key, spec in {
            "target": (
                "test.model.tax-rate.ratio",
                definitions["tax_rate"],
                definitions["tax_liability"],
                definitions["tax_base"],
                "parameter",
            ),
            "source_tax": (
                "test.catalog.tax-rate.ratio",
                definitions["tax_rate"],
                definitions["tax_liability"],
                definitions["tax_base"],
                "parameter",
            ),
            "fiscal": (
                "test.catalog.balance-gdp.ratio",
                definitions["balance_gdp"],
                definitions["balance"],
                definitions["gdp"],
                "flow",
            ),
        }.items()
    }
    profile = MeasurementBindingProfile(
        profile_id="test.tax-rate.percent-ratio",
        revision="fixture-r1",
        required_axes=(
            MeasurementAxis.QUANTITY_KIND,
            MeasurementAxis.MEASURE_FORM,
            MeasurementAxis.UNIT_ID,
            MeasurementAxis.NUMERATOR_REF,
            MeasurementAxis.DENOMINATOR_REF,
            MeasurementAxis.TIME_SUPPORT,
            MeasurementAxis.TEMPORAL_GRANULARITY,
            MeasurementAxis.AGGREGATION,
            MeasurementAxis.GRAIN,
            MeasurementAxis.POPULATION_REF,
        ),
        **(
            {
                "schema_version": "polisyos.catalog.measurement_binding_profile.v2",
                "optional_axes": (MeasurementAxis.METHODOLOGY_REF,),
            }
            if methodology_ref is not None
            else {}
        ),
    )
    profile_ref = store.put_json(
        profile,
        PutOptions(
            kind=profile.ARTIFACT_KIND,
            media_type=profile.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=profile.ARTIFACT_SCHEMA_NAME,
                version="2.0" if methodology_ref is not None else "1.0",
            ),
        ),
        return_selected_profile=True,
    )
    port = ModelInputPort(
        port_id="income-tax-rate",
        slot_id="global.tax_rate",
        state_path="tax_rate",
        unit_id="ratio",
        purpose="outcome_validation",
        semantic_definition_ref=definitions["tax_rate"],
        representation_ref=representations["target"],
        binding_profile_ref=MeasurementBindingProfileRef.model_validate(profile_ref.model_dump()),
        scope=ModelInputScope(
            population_ref="population:country",
            geography_ref="UA",
            jurisdiction_ref="UA",
            period_start=date(2022, 1, 1),
            period_end=date(2022, 12, 31),
            time_role="observation_time",
            period_basis="calendar_year",
        ),
    )
    selected_refs = {
        kind: store.put_bytes(
            f"selected {kind}".encode(),
            PutOptions(kind=kind, media_type="application/json"),
            return_selected_profile=True,
        )
        for kind in ("foundry.program_graph", "foundry.exec_plan", "core.registry_bundle")
    }
    interface_ref = persist_program_graph_input_interface(
        store,
        ProgramGraphInputInterface(
            program_graph_ref=ProgramGraphRef.model_validate(
                selected_refs["foundry.program_graph"].model_dump()
            ),
            exec_plan_ref=ExecPlanRef.model_validate(
                selected_refs["foundry.exec_plan"].model_dump()
            ),
            registry_bundle_ref=selected_refs["core.registry_bundle"],
            ports=(port,),
        ),
    )
    return SelectedVariableBindingRef.model_validate(interface_ref.model_dump()), {
        "tax_rate_definition": definitions["tax_rate"],
        "tax_rate_representation": representations["source_tax"],
        "fiscal_definition": definitions["balance_gdp"],
        "fiscal_representation": representations["fiscal"],
    }


def _definition_with_selected_evidence(
    store: FileSystemCAS,
) -> tuple[VariableSemanticDefinition, SelectedVariableBindingRef]:
    evidence = store.put_bytes(
        b"Meaning: a bounded test-owned semantic definition.\n",
        PutOptions(kind="test.semantic_definition_evidence", media_type="text/plain"),
        return_selected_profile=True,
    )
    evidence_ref = SelectedVariableBindingRef.model_validate(evidence.model_dump(mode="json"))
    return (
        VariableSemanticDefinition(
            namespace="test",
            stable_id="measurement",
            revision="1",
            meaning="A test-owned semantic meaning.",
            definition_evidence_refs=(evidence_ref,),
        ),
        evidence_ref,
    )


def _selected_json_ref(store: FileSystemCAS, kind: str, ref_type):
    raw_ref = store.put_json(
        {"fixture_kind": kind},
        PutOptions(kind=kind, media_type="application/json"),
        return_selected_profile=True,
    )
    return ref_type.model_validate(raw_ref.model_dump(mode="json"))


def _entity_vector_source_fixture(
    store: FileSystemCAS,
    *,
    payload: object,
    member_pointer: str,
    values_pointer: str,
) -> tuple[SelectedEntityVectorSourceMeaning, ModelInputPort]:
    view_ref = store.put_json(
        payload,
        PutOptions(kind="test.entity_vector_source_view", media_type="application/json"),
        return_selected_profile=True,
    )
    axis_result = build_selected_source_entity_axis(
        store=store,
        source_view_ref=view_ref,
        namespace="test:households",
        member_values_pointer=member_pointer,
        limits=CoreJsonReadLimits(
            max_bytes=32_000,
            max_depth=8,
            max_elements=128,
            max_manifest_bytes=32_000,
        ),
    )
    axis = axis_result.axis
    selected_axis_ref = SelectedVariableBindingRef.model_validate(
        axis_result.ref.model_dump(mode="json")
    )
    semantic_definition_ref = _selected_json_ref(
        store, "catalog.variable_semantic_definition", VariableSemanticDefinitionRef
    )
    representation_ref = _selected_json_ref(
        store, "catalog.variable_representation", VariableRepresentationRef
    )
    profile_ref = _selected_json_ref(
        store, "catalog.measurement_binding_profile", MeasurementBindingProfileRef
    )
    registry_ref = _selected_json_ref(store, "core.registry_bundle", SelectedVariableBindingRef)
    scope = ModelInputScope(
        population_ref="population:households",
        geography_ref="UA",
        jurisdiction_ref="UA",
        period_start=date(2022, 1, 1),
        period_end=date(2022, 12, 31),
        time_role="observation_time",
        period_basis="calendar_year",
    )
    source_meaning = SelectedEntityVectorSourceMeaning(
        source_descriptor=SelectedEntityVectorSourceDescriptor(
            source_view_ref=view_ref,
            member_ids_pointer=member_pointer,
            values_pointer=values_pointer,
        ),
        source_definition_ref=semantic_definition_ref,
        source_representation_ref=representation_ref,
        source_registry_bundle_ref=registry_ref,
        source_scope=scope,
    )
    port = ModelInputPort(
        port_id="gini-income",
        slot_id="distribution.income",
        carrier="method_input",
        unit_id="value",
        purpose="simulation_input",
        semantic_definition_ref=semantic_definition_ref,
        representation_ref=representation_ref,
        binding_profile_ref=profile_ref,
        scope=scope,
        entity_axis_ref=selected_axis_ref,
        physical_encoding=ModelInputPhysicalEncoding(
            shape=(len(axis.members),), dtype="float64", max_absolute_error=Decimal("0")
        ),
    )
    return source_meaning, port


def _persist_entity_axis_variant(
    store: FileSystemCAS,
    axis: SelectedEntityAxis,
    members: tuple[EntityAxisMemberId, ...],
    *,
    manifest_version: str = "2.0",
    lineage_role: str = "selected_source_view",
):
    canonical_members = tuple(sorted(members, key=entity_axis_member_sort_key))
    variant = SelectedEntityAxis.model_validate(
        axis.model_dump(mode="python")
        | {
            "members": canonical_members,
            "cardinality": len(canonical_members),
            "membership_sha256": entity_axis_membership_digest(canonical_members),
            "axis_sha256": entity_axis_digest(
                identity_basis=axis.identity_basis,
                namespace=axis.namespace,
                source_view_ref=axis.source_view_ref,
                model_revision=axis.model_revision,
                member_values_pointer=axis.member_values_pointer,
                membership_provenance=axis.membership_provenance,
                model_selection_status=axis.model_selection_status,
                members=canonical_members,
                cardinality=len(canonical_members),
            ),
        }
    )
    assert variant.source_view_ref is not None
    ref = store.put_json(
        variant,
        PutOptions(
            kind=variant.ARTIFACT_KIND,
            media_type=variant.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=variant.ARTIFACT_SCHEMA_NAME, version=manifest_version),
            inputs=[input_ref_from_artifact_ref(variant.source_view_ref, role=lineage_role)],
        ),
        return_selected_profile=True,
    )
    return SelectedVariableBindingRef.model_validate(ref.model_dump(mode="json"))


def test_catalog_entity_vector_replay_recomputes_typed_membership_and_layout(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    raw_members = ("b", 1, "1", 2)
    expected_members = tuple(
        sorted(
            (
                EntityAxisMemberId(kind="string", value="b"),
                EntityAxisMemberId(kind="integer", value=1),
                EntityAxisMemberId(kind="string", value="1"),
                EntityAxisMemberId(kind="integer", value=2),
            ),
            key=entity_axis_member_sort_key,
        )
    )
    payload = {"entity_ids": list(raw_members), "values": [10, 20, 30, 40]}
    meaning, port = _entity_vector_source_fixture(
        store,
        payload=payload,
        member_pointer="/entity_ids",
        values_pointer="/values",
    )
    axis_ref = port.entity_axis_ref
    assert axis_ref is not None
    read_limits = CoreJsonReadLimits(
        max_bytes=32_000,
        max_depth=8,
        max_elements=128,
        max_manifest_bytes=32_000,
    )
    assert store.get_manifest(axis_ref).artifact_schema.version == "2.0"
    selected_axis = validate_core_model_json_artifact(SelectedEntityAxis, store, axis_ref)
    assert selected_axis.members == expected_members

    replayed = _replay_entity_vector_source_layout(
        store,
        source_meaning=meaning,
        model_port=port,
        axis_ref=axis_ref,
        read_limits=read_limits,
    )
    assert replayed.members == expected_members
    assert tuple((member.kind, member.value) for member in replayed.members) == (
        ("integer", 1),
        ("integer", 2),
        ("string", "1"),
        ("string", "b"),
    )
    fresh_store = FileSystemCAS.open_existing_read_only(store.root)
    fresh_replay = _replay_entity_vector_source_layout(
        fresh_store,
        source_meaning=meaning,
        model_port=port,
        axis_ref=axis_ref,
        read_limits=read_limits,
    )
    assert fresh_replay == replayed

    wrong_members = tuple(
        EntityAxisMemberId(kind="integer", value=9)
        if member.kind == "integer" and member.value == 2
        else member
        for member in expected_members
    )
    wrong_axis_ref = _persist_entity_axis_variant(store, replayed, wrong_members)
    wrong_port = ModelInputPort.model_validate(
        port.model_dump(mode="python") | {"entity_axis_ref": wrong_axis_ref}
    )
    with pytest.raises(_AssessmentRefusal, match="entity_vector_source_axis_membership_mismatch"):
        _replay_entity_vector_source_layout(
            store,
            source_meaning=meaning,
            model_port=wrong_port,
            axis_ref=wrong_axis_ref,
            read_limits=read_limits,
        )

    wrong_role_ref = _persist_entity_axis_variant(
        store, replayed, replayed.members, lineage_role="unrelated_source"
    )
    wrong_role_port = ModelInputPort.model_validate(
        port.model_dump(mode="python") | {"entity_axis_ref": wrong_role_ref}
    )
    with pytest.raises(_AssessmentRefusal, match="entity_vector_axis_lineage_mismatch"):
        _replay_entity_vector_source_layout(
            store,
            source_meaning=meaning,
            model_port=wrong_role_port,
            axis_ref=wrong_role_ref,
            read_limits=read_limits,
        )

    unsupported_axis_ref = _persist_entity_axis_variant(
        store, replayed, replayed.members, manifest_version="9.9"
    )
    unsupported_port = ModelInputPort.model_validate(
        port.model_dump(mode="python") | {"entity_axis_ref": unsupported_axis_ref}
    )
    with pytest.raises(
        _AssessmentRefusal,
        match="canon_profile_typed_artifact_schema_version_unsupported",
    ):
        _replay_entity_vector_source_layout(
            store,
            source_meaning=meaning,
            model_port=unsupported_port,
            axis_ref=unsupported_axis_ref,
            read_limits=read_limits,
        )

    list_payload = [list(raw_members), [10, 20, 30, 40]]
    wrong_container_meaning, wrong_container_port = _entity_vector_source_fixture(
        store,
        payload=list_payload,
        member_pointer="/0",
        values_pointer="/1",
    )
    wrong_container_axis_ref = wrong_container_port.entity_axis_ref
    assert wrong_container_axis_ref is not None
    with pytest.raises(_AssessmentRefusal, match="entity_vector_source_json_container_invalid"):
        _replay_entity_vector_source_layout(
            store,
            source_meaning=wrong_container_meaning,
            model_port=wrong_container_port,
            axis_ref=wrong_container_axis_ref,
            read_limits=read_limits,
        )

    source_view_ref = meaning.source_descriptor.source_view_ref
    source_blob, _ = store._paths(source_view_ref.artifact_id)
    source_bytes = source_blob.read_bytes()
    source_mode = stat.S_IMODE(source_blob.stat().st_mode)
    source_blob.unlink()
    try:
        with pytest.raises(_AssessmentRefusal):
            _replay_entity_vector_source_layout(
                fresh_store,
                source_meaning=meaning,
                model_port=port,
                axis_ref=axis_ref,
                read_limits=read_limits,
            )
    finally:
        source_blob.write_bytes(source_bytes)
        source_blob.chmod(source_mode)


def test_catalog_reopens_content_bound_definition_evidence(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    definition, _ = _definition_with_selected_evidence(store)

    _reopen_definition_evidence(store, definition)


def test_catalog_refuses_when_selected_definition_evidence_bytes_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    definition, selected_ref = _definition_with_selected_evidence(store)

    def missing_selected_bytes(ref):
        if ref.artifact_id == selected_ref.artifact_id:
            raise FileNotFoundError("removed selected source documentation bytes")
        return store.get_bytes(ref)

    monkeypatch.setattr(store, "get_bytes", missing_selected_bytes)

    with pytest.raises(_AssessmentRefusal, match="evidence_bytes_unavailable"):
        _reopen_definition_evidence(store, definition)


def test_native_catalog_ratio_candidate_distinguishes_tax_rate_from_fiscal_balance_to_gdp(
    tmp_path: Path,
) -> None:
    """Check Catalog-only correspondence; this is not compiled tax-rate input or Gate A."""
    store = FileSystemCAS(tmp_path / "cas")
    interface_ref, selected_refs = _fixture_model_interface(store)
    fields = (
        ("test.policy.income_tax_rate", "tax_rate_percent", 0.0, 100.0),
        ("test.fiscal.balance_to_gdp", "fiscal_balance_percent_gdp", -100.0, 100.0),
    )
    native_owner = make_native_multivariable_active_projections(
        tmp_path / "native-catalog",
        source_rows=[
            {
                "country_code": "UA",
                "year": 2022,
                "tax_rate_percent": 20.0,
                "fiscal_balance_percent_gdp": 20.0,
                "condition_json": json.dumps(
                    {
                        "population_ref": "population:country",
                        "geography_ref": "UA",
                        "jurisdiction_ref": "UA",
                        "time_period_basis": "calendar_year",
                    },
                    sort_keys=True,
                ),
            }
        ],
        variable_specs=tuple(
            {
                "target_variable": target,
                "raw_field": field,
                "raw_unit": "percent",
                "canonical_unit": "ratio",
                "unit_transform": "fixed_multiplicative",
                "unit_transform_ref": "fabric://units/fixed-multiplicative/v1",
                "valid_min": low,
                "valid_max": high,
            }
            for target, field, low, high in fields
        ),
        condition_units_by_raw_field={field: "percent" for _, field, _, _ in fields},
        artifact_store=store,
        return_selected_raw_profile=True,
    )
    try:
        tax_projection = native_owner.projections["test.policy.income_tax_rate"]
        fiscal_projection = native_owner.projections["test.fiscal.balance_to_gdp"]
        (tax_row,) = tax_projection.observations
        (fiscal_row,) = fiscal_projection.observations
        for observation in (tax_row.observation, fiscal_row.observation):
            assert float(observation.value) == pytest.approx(0.2)
            assert observation.unit_transform_evidence is not None
            assert observation.unit_transform_evidence.raw_unit == "percent"
            assert observation.unit_transform_evidence.canonical_unit == "ratio"
            assert observation.unit_transform_evidence.multiplier == "0.01"
        assert json.loads(tax_row.observation.condition_json) == json.loads(
            fiscal_row.observation.condition_json
        )
        assert (tax_row.observation.country_code, tax_row.observation.year) == (
            fiscal_row.observation.country_code,
            fiscal_row.observation.year,
        )

        def assess(projection, row, definition_key: str, representation_key: str):
            passport = AdmissionPassport.model_validate(
                load_verified_epoch_statement(
                    store=store,
                    ref=projection.passport_ref,
                    expected_kind="epoch.acquisition_passport_snapshot",
                )
            )
            return assess_measurement_to_model_candidate(
                store,
                native_owner.overlay,
                receipt_ref=projection.receipt_ref,
                passport=passport,
                authority=native_owner.authority,
                observation_id=row.observation.observation_id,
                source_definition_ref=selected_refs[definition_key],
                source_representation_ref=selected_refs[representation_key],
                model_interface_ref=interface_ref,
                port_id="income-tax-rate",
            )

        tax_candidate = assess(
            tax_projection, tax_row, "tax_rate_definition", "tax_rate_representation"
        )
        assert tax_candidate.status == "candidate", tax_candidate.refusal_codes
        assert tax_candidate.semantic_correspondence == "recomputed"
        assert tax_candidate.independent_origin == "not_established"
        assert tax_candidate.source_currentness == "not_established"
        assert "external_empirical_origin_not_established" in tax_candidate.limitation_codes

        fiscal_negative = assess(
            fiscal_projection, fiscal_row, "fiscal_definition", "fiscal_representation"
        )
        assert fiscal_negative.status == "refused"
        assert fiscal_negative.semantic_correspondence == "not_established"
        assert "same_definition_profile_requires_exact_definition" in (
            fiscal_negative.refusal_codes
        )
        assert fiscal_negative.correspondence_basis_ref is None

        assert (
            assess(tax_projection, tax_row, "tax_rate_definition", "tax_rate_representation").status
            == "candidate"
        )
    finally:
        native_owner.overlay.close()


def _fresh_correspondence_result(store: FileSystemCAS, basis_ref: ArtifactRef) -> dict:
    """Replay a persisted Catalog basis offline, without current-use permission."""
    code = """
import sys
from polisyos.core.artifacts import validate_core_model_json_artifact
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts import load_program_graph_input_interface
from polisyos.core.contracts.epoch import load_verified_epoch_statement
from polisyos.core.contracts.variable_binding import (
    MeasurementBindingProfile, ScopedCorrespondenceBasis, ScopedCorrespondenceBasisRef,
    ScopedMeasurementOccurrence, VariableSemanticDefinition,
    evaluate_scoped_correspondence_basis, load_variable_representation,
    replay_scoped_measurement_occurrence, scoped_source_selection_from_passport_mapping,
)
from polisyos.data_forge.read_api import catalog as catalog_read_api
store = FileSystemCAS(sys.argv[1])
ref = ScopedCorrespondenceBasisRef.model_validate_json(sys.argv[2])
basis = validate_core_model_json_artifact(ScopedCorrespondenceBasis, store, ref)
occurrence = validate_core_model_json_artifact(
    ScopedMeasurementOccurrence, store, basis.occurrence_ref,
)
passport = load_verified_epoch_statement(
    store=store, ref=occurrence.source_passport_ref,
    expected_kind="epoch.acquisition_passport_snapshot",
)
source = scoped_source_selection_from_passport_mapping(
    passport, source_receipt_ref=occurrence.source_receipt_ref,
    source_passport_ref=occurrence.source_passport_ref,
    source_boundary_candidate_ref=occurrence.source_boundary_candidate_ref,
    source_record_ref=occurrence.source_record_ref,
)
replayed = replay_scoped_measurement_occurrence(
    catalog_read_api.read_scoped_measurement_source_body(
        store, passport_mapping=passport, source_selection=source,
    ), observation_id=occurrence.observation_id,
    source_selection=source, unit_transform_evidence=occurrence.unit_transform_evidence,
)
interface = load_program_graph_input_interface(store, basis.model_interface_ref)
ports = [port for port in interface.ports if port.port_id == basis.model_port_id]
assert len(ports) == 1
result = evaluate_scoped_correspondence_basis(
    basis=basis, occurrence_ref=basis.occurrence_ref, occurrence=occurrence,
    replayed_occurrence=replayed, source_selection=source,
    source_definition_ref=basis.source_definition_ref,
    source_definition=validate_core_model_json_artifact(
        VariableSemanticDefinition, store, basis.source_definition_ref,
    ),
    source_representation_ref=basis.source_representation_ref,
    source_representation=load_variable_representation(store, basis.source_representation_ref),
    target_definition_ref=basis.target_definition_ref,
    target_definition=validate_core_model_json_artifact(
        VariableSemanticDefinition, store, basis.target_definition_ref,
    ),
    target_representation_ref=basis.target_representation_ref,
    target_representation=load_variable_representation(store, basis.target_representation_ref),
    binding_profile_ref=basis.binding_profile_ref,
    profile=validate_core_model_json_artifact(MeasurementBindingProfile, store, basis.binding_profile_ref),
    model_interface_ref=basis.model_interface_ref, model_port=ports[0],
)
print(result.model_dump_json())
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(store.root), basis_ref.model_dump_json()],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return json.loads(result.stdout)


def test_live_scoped_measurement_replays_in_a_fresh_reader_and_refuses_removed_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admitted source, selected scope and model binding meet in real CAS."""
    from polisyos.core.artifacts import (
        artifact_ref_identity_key,
        validate_core_model_json_artifact,
    )
    from polisyos.core.contracts.variable_binding import (
        ScopedMeasurementOccurrence,
        scoped_measurement_occurrence_manifest_inputs,
    )
    from polisyos.data_forge.domains.catalog.knowledge.overlay import OverlayAdmissionError
    from polisyos.data_forge.read_api import catalog as catalog_read_api
    from tests._helpers.lane01_wdi_profiles import CandidateWDIProfile
    from tests._helpers.semantic_epoch_native import make_native_live_measurement_history
    from tests.integration.runtime_quality.test_program_graph_held_out_fund_binding import (
        _fund_port,
    )
    from tests.unit.runtime.quality.test_model_input_requirements import _opening_stock_port

    store = FileSystemCAS(tmp_path / "cas")
    port = _fund_port(store, _opening_stock_port(store), fund="treasury")
    graph_refs = {
        kind: store.put_bytes(
            f"selected {kind}".encode(),
            PutOptions(kind=kind, media_type="application/json"),
            return_selected_profile=True,
        )
        for kind in ("foundry.program_graph", "foundry.exec_plan", "core.registry_bundle")
    }
    interface_ref = SelectedVariableBindingRef.model_validate(
        persist_program_graph_input_interface(
            store,
            ProgramGraphInputInterface(
                program_graph_ref=ProgramGraphRef.model_validate(
                    graph_refs["foundry.program_graph"].model_dump()
                ),
                exec_plan_ref=ExecPlanRef.model_validate(
                    graph_refs["foundry.exec_plan"].model_dump()
                ),
                registry_bundle_ref=graph_refs["core.registry_bundle"],
                ports=(port,),
            ),
        ).model_dump()
    )
    profile = CandidateWDIProfile(
        construct="test.treasury.opening-cash",
        indicator_id="POLICYOS.FIXTURE.TREASURY.STOCK",
        source_title="Test-owned annual treasury stock (current US$)",
        source_description="Controlled test values; external empirical origin is not established.",
        target_slot="test.treasury.opening-cash",
        raw_unit="usd",
        canonical_unit="usd",
        transform="identity",
        transform_ref="fabric://units/usd-identity/v1",
        population="population:treasury",
        fixture_value=640.0,
        source_provenance_class="observed",
        valid_min=0.0,
        valid_max=10_000.0,
        country_code="UKR",
        country_id="UA",
        year=2022,
    )
    history = make_native_live_measurement_history(
        tmp_path / "source",
        profile=profile,
        semantic_definition_ref=port.semantic_definition_ref,
        representation_ref=port.representation_ref,
        attempt_ids=("scoped-source-a",),
        artifact_store=store,
        monkeypatch=monkeypatch,
        source_measure_scope={
            "population": "population:treasury",
            "temporal_granularity": "annual",
            "source_geography_id": "UA",
            "geography_ref": "UA",
            "jurisdiction_ref": "UA",
            "time_period_basis": "calendar_year",
        },
    )
    try:
        active = history.admit(640.0)
        projection = active.projections[history.entry.target_variable]
        (row,) = projection.observations
        assert row.observation.value == 640.0

        occurrence_ref = catalog_read_api.materialize_activated_measurement_occurrence(
            store,
            history.overlay,
            receipt_ref=projection.receipt_ref,
            passport=active.passport,
            authority=history.authority,
            observation_id=row.observation.observation_id,
        )
        assert occurrence_ref.manifest_profile_sha256 is not None
        occurrence = validate_core_model_json_artifact(
            ScopedMeasurementOccurrence, store, occurrence_ref
        )
        assert occurrence.observation_id == row.observation.observation_id
        assert occurrence.canonical_value == str(row.observation.value)
        assert occurrence.year == 2022
        assert occurrence.source_scope.geography_ref == "UA"
        assert occurrence.source_scope.jurisdiction_ref == "UA"
        assert artifact_ref_identity_key(occurrence.source_receipt_ref) == (
            artifact_ref_identity_key(projection.receipt_ref)
        )

        fresh_store = FileSystemCAS(store.root)
        stored_occurrence, legacy_replayed_occurrence, legacy_source_selection = (
            catalog_read_api.replay_selected_scoped_measurement_facts(fresh_store, occurrence_ref)
        )
        owner_stored_occurrence, replayed_occurrence, source_selection = (
            catalog_read_api.replay_selected_scoped_measurement_facts(
                fresh_store, occurrence_ref, authority=history.authority
            )
        )
        assert stored_occurrence == occurrence == replayed_occurrence
        assert owner_stored_occurrence == stored_occurrence
        assert legacy_replayed_occurrence == replayed_occurrence
        assert legacy_source_selection == source_selection
        declared_scope = ModelInputScope(
            population_ref="population:treasury",
            geography_ref="UA",
            jurisdiction_ref="UA",
            period_start=date(2022, 1, 1),
            period_end=date(2022, 12, 31),
            time_role="observation_time",
            period_basis="calendar_year",
        )
        scoped = catalog_read_api.select_activated_measurement_scope(
            store,
            history.overlay,
            receipt_ref=projection.receipt_ref,
            passport=active.passport,
            authority=history.authority,
            requested_scope=declared_scope,
            dataset_version=active.passport.dataset_version,
        )
        assert scoped.source_selection == source_selection
        assert scoped.selected_rows == ((row.observation.observation_id, row.row_content_sha256),)
        assert replayed_occurrence.source_scope == declared_scope
        assert source_selection.source_receipt_ref == occurrence.source_receipt_ref
        assert source_selection.source_passport_ref == occurrence.source_passport_ref
        assert (
            source_selection.source_boundary_candidate_ref
            == occurrence.source_boundary_candidate_ref
        )
        assert source_selection.source_record_ref == occurrence.source_record_ref
        assert tuple(fresh_store.get_manifest(occurrence_ref).inputs) == (
            scoped_measurement_occurrence_manifest_inputs(occurrence)
        )

        from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
            AcquisitionAuthorityEntry,
            build_authority_entry,
        )

        passport_mapping = active.passport.model_dump(mode="json")
        source_entry = AcquisitionAuthorityEntry.model_validate(
            passport_mapping["source_authority_entry"]
        )
        unregistered_entry = build_authority_entry(
            **{
                **source_entry.identity_payload(),
                "title": source_entry.title + " (unregistered replay control)",
            }
        )
        mismatched_passport = dict(passport_mapping)
        mismatched_passport["source_authority_entry"] = unregistered_entry.model_dump(mode="json")
        mismatched_passport["authority_entry_id"] = unregistered_entry.entry_id
        with pytest.raises(ValueError, match="scoped_source_live_authority_unresolved"):
            read_scoped_measurement_source_body(
                fresh_store,
                passport_mapping=mismatched_passport,
                source_selection=source_selection,
                authority=history.authority,
            )

        raw_ref = active.evidence.raw_artifact_ref
        assert raw_ref is not None
        actual_get = store.get_bytes

        def missing_raw(ref):
            if isinstance(ref, ArtifactRef) and artifact_ref_identity_key(
                ref
            ) == artifact_ref_identity_key(raw_ref):
                raise FileNotFoundError("test removed the selected raw source")
            return actual_get(ref)

        with monkeypatch.context() as context:
            context.setattr(store, "get_bytes", missing_raw)
            with pytest.raises(_AssessmentRefusal):
                catalog_read_api.replay_selected_scoped_measurement_facts(store, occurrence_ref)
            with pytest.raises(_AssessmentRefusal):
                catalog_read_api.replay_selected_scoped_measurement_facts(
                    store, occurrence_ref, authority=history.authority
                )
            with pytest.raises(OverlayAdmissionError):
                catalog_read_api.materialize_activated_measurement_occurrence(
                    store,
                    history.overlay,
                    receipt_ref=projection.receipt_ref,
                    passport=active.passport,
                    authority=history.authority,
                    observation_id=row.observation.observation_id,
                )

        def assess():
            return assess_measurement_to_model_candidate(
                store,
                history.overlay,
                receipt_ref=projection.receipt_ref,
                passport=active.passport,
                authority=history.authority,
                observation_id=row.observation.observation_id,
                source_definition_ref=port.semantic_definition_ref,
                source_representation_ref=port.representation_ref,
                model_interface_ref=interface_ref,
                port_id=port.port_id,
            )

        result = assess()
        assert result.status == "candidate", result.refusal_codes
        assert result.correspondence_basis_ref is not None
        assert result.independent_origin == result.source_currentness == "not_established"
        fresh = _fresh_correspondence_result(store, result.correspondence_basis_ref)
        assert fresh["status"] == "candidate", fresh
        assert fresh["semantic_correspondence"] == "recomputed"

        raw_ref = active.evidence.raw_artifact_ref
        assert raw_ref is not None
        actual_get = store.get_bytes

        def missing_raw(ref):
            if isinstance(ref, ArtifactRef) and artifact_ref_identity_key(
                ref
            ) == artifact_ref_identity_key(raw_ref):
                raise FileNotFoundError("test removed the selected raw source")
            return actual_get(ref)

        with monkeypatch.context() as context:
            context.setattr(store, "get_bytes", missing_raw)
            refused = assess()
            assert refused.status == "refused"
            assert refused.refusal_codes == ("source_activation_live_source_execution_unresolved",)
        assert assess().status == "candidate"
    finally:
        history.overlay.close()


def test_live_owner_replay_checks_declared_source_geography_beyond_transport_country(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retained transport country and declared source-native geography are distinct."""
    from polisyos.data_forge.read_api import catalog as catalog_read_api
    from polisyos.fabric.data_plane import resolve_raw_response_body
    from polisyos.runtime.quality.acquisition_executor import (
        LiveAcquisitionExecutionError,
        execute_live_catalog_acquisition,
    )
    from tests._helpers.acquisition_production import (
        _constraints,
        _entry,
        _family_receipt,
        _normalized_rows,
        _raw_body,
        _resolver,
        _write_family_receipt,
        intercepted_wdi_transport,
    )

    repo_root = tmp_path / "catalog"
    original_entry = _entry()
    entry_values = {
        name: getattr(original_entry, name)
        for name in type(original_entry).model_fields
        if name != "entry_id"
    }
    entry_values["source_measure_scope"] = catalog_read_api.AcquisitionSourceMeasureScope(
        source_geography_id="UA",
        geography_ref="UA",
        jurisdiction_ref="UA",
        population="national_economy",
        temporal_granularity="annual",
        time_period_basis="calendar_year",
    )
    entry = catalog_read_api.build_authority_entry(**entry_values)
    valid_attempt, mismatched_attempt = "wdi-geography-accepted", "wdi-geography-refused"
    provisions = tuple(
        _write_family_receipt(
            repo_root,
            entry_id=entry.entry_id,
            attempt_id=attempt,
            receipt=_family_receipt(attempt_id=attempt),
            receipt_path=f"evidence/{attempt}.json",
        )
        for attempt in (valid_attempt, mismatched_attempt)
    )
    authority, _ = _resolver(repo_root, authority_entry=entry, live_harness_receipts=provisions)
    fresh_authority = catalog_read_api.CanonicalAcquisitionAuthority.from_provision(
        repo_root=repo_root, baseline_path=authority.baseline_path
    )
    store = FileSystemCAS(tmp_path / "cas")
    constraints = _constraints()

    valid_body = _raw_body(_normalized_rows())
    changed = json.loads(valid_body)
    assert changed[1][0]["countryiso3code"] == "UKR"
    assert changed[1][0]["country"]["id"] == "UA"
    changed[1][0]["country"]["id"] = "US"
    changed_body = json.dumps(changed, sort_keys=True, separators=(",", ":")).encode()
    responses = iter((valid_body, changed_body))
    transport_calls = intercepted_wdi_transport(
        monkeypatch, response_factory=lambda _method, _url, _params: next(responses)
    )

    def acquire(attempt: str) -> catalog_read_api.LiveSourceExecutionEvidence:
        return execute_live_catalog_acquisition(
            authority=authority,
            entry_id=entry.entry_id,
            attempt_id=attempt,
            constraints=constraints,
            journal_path=tmp_path / "live-journal.jsonl",
            cas_root=store.root,
            artifact_store=store,
        )

    healthy = acquire(valid_attempt)
    fresh_store = FileSystemCAS(store.root)
    result = fresh_authority.resolve_live_source_execution(entry.entry_id, healthy, fresh_store)
    assert result.data.to_dict(orient="records") == _normalized_rows()
    assert healthy.raw_artifact_ref is not None
    assert (
        resolve_raw_response_body(healthy.raw_evidence_ref)
        == (fresh_store.get_bytes(healthy.raw_artifact_ref))
        == valid_body
    )

    built_proofs: list[catalog_read_api.LiveSourceExecutionEvidence] = []
    original_replay = authority.resolve_live_source_execution

    def observe_proof(
        entry_id: str,
        proof: catalog_read_api.LiveSourceExecutionEvidence,
        artifact_store: FileSystemCAS,
    ):
        built_proofs.append(proof)
        return original_replay(entry_id, proof, artifact_store)

    with monkeypatch.context() as context:
        context.setattr(authority, "resolve_live_source_execution", observe_proof)
        with pytest.raises(
            LiveAcquisitionExecutionError, match=r"^source_declared_geography_mismatch:"
        ) as exc:
            acquire(mismatched_attempt)

    assert isinstance(exc.value.__cause__, catalog_read_api.AcquisitionAuthorityError)
    assert exc.value.__cause__.code == "source_declared_geography_mismatch"
    (rejected,) = built_proofs
    assert rejected.raw_artifact_ref is not None
    assert (
        resolve_raw_response_body(rejected.raw_evidence_ref)
        == (fresh_store.get_bytes(rejected.raw_artifact_ref))
        == changed_body
    )
    assert rejected.raw_body_sha256 == "sha256:" + hashlib.sha256(changed_body).hexdigest()
    assert rejected.normalized_result_content_sha256 == rejected.raw_body_sha256
    with pytest.raises(
        catalog_read_api.AcquisitionAuthorityError, match=r"^source_declared_geography_mismatch"
    ):
        fresh_authority.resolve_live_source_body(entry.entry_id, rejected, fresh_store)
    assert len(transport_calls) == 2
    assert transport_calls[0] == transport_calls[1]


def test_live_v2_passport_replays_owner_body_but_keeps_missing_population_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retain the supported v2 live admission without an embedded scope entry."""
    from polisyos.core.contracts.variable_binding import replay_scoped_measurement_occurrence
    from polisyos.data_forge.read_api import catalog as catalog_read_api
    from tests._helpers.lane01_wdi_profiles import CandidateWDIProfile
    from tests._helpers.semantic_epoch_native import make_native_live_measurement_history

    store = FileSystemCAS(tmp_path / "cas")
    definition_ref = _definition(
        store,
        "test.treasury",
        "opening_cash",
        "Controlled annual treasury opening-cash stock.",
    )
    representation = VariableRepresentation(
        representation_id="test.treasury.opening-cash",
        revision="fixture-r1",
        semantic_definition_ref=definition_ref,
        quantity_kind="stock",
        measure_form="absolute",
        unit_id="usd",
        scale_to_unit=Decimal("1"),
        time_support="instant",
        temporal_granularity="annual",
        aggregation="last",
        grain=("jurisdiction",),
        population_ref="population:treasury",
    )
    representation_ref = VariableRepresentationRef.model_validate(
        store.put_json(
            representation,
            PutOptions(
                kind=representation.ARTIFACT_KIND,
                media_type=representation.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=representation.ARTIFACT_SCHEMA_NAME,
                    version=representation.ARTIFACT_SCHEMA_VERSION,
                ),
                inputs=list(variable_representation_manifest_inputs(representation)),
            ),
            return_selected_profile=True,
        ).model_dump(mode="json")
    )
    profile = CandidateWDIProfile(
        construct="test.treasury.opening-cash",
        indicator_id="POLICYOS.FIXTURE.TREASURY.STOCK",
        source_title="Test-owned annual treasury stock (current US$)",
        source_description="Controlled test values; external empirical origin is not established.",
        target_slot="test.treasury.opening-cash",
        raw_unit="usd",
        canonical_unit="usd",
        transform="identity",
        transform_ref="fabric://units/usd-identity/v1",
        population="population:treasury",
        fixture_value=640.0,
        source_provenance_class="observed",
        valid_min=0.0,
        valid_max=10_000.0,
        country_code="UKR",
        country_id="UA",
        year=2022,
    )
    history = make_native_live_measurement_history(
        tmp_path / "source",
        profile=profile,
        semantic_definition_ref=definition_ref,
        representation_ref=representation_ref,
        attempt_ids=("scoped-source-v2",),
        artifact_store=store,
        monkeypatch=monkeypatch,
        source_measure_scope={
            "population": "population:treasury",
            "temporal_granularity": "annual",
        },
    )
    try:
        active = history.admit(640.0)
        assert (
            active.passport.schema_version == "polisyos.runtime.acquisition_admission_passport.v2"
        )
        assert active.passport.source_authority_entry is None
        projection = active.projections[history.entry.target_variable]
        (row,) = projection.observations
        source_selection = _source_selection_for_projection(
            store,
            projection=projection,
            receipt_ref=projection.receipt_ref,
            passport=active.passport,
        )
        passport_mapping = active.passport.model_dump(mode="json")
        legacy_body = read_scoped_measurement_source_body(
            store,
            passport_mapping=passport_mapping,
            source_selection=source_selection,
        )
        unsupported_legacy_request = dict(passport_mapping)
        unsupported_legacy_request["registration"] = dict(
            passport_mapping["registration"],
            request_dataset_id="unregistered.dataset",
        )

        from polisyos.data_forge.domains.catalog.knowledge import acquisition_authority

        def fail_legacy_raw_read(*_args, **_kwargs):
            pytest.fail("unsupported legacy selection reached the raw source reader")

        with monkeypatch.context() as context:
            context.setattr(
                acquisition_authority,
                "read_selected_live_raw_source",
                fail_legacy_raw_read,
            )
            with pytest.raises(ValueError, match="scoped_source_live_carrier_mismatch"):
                read_scoped_measurement_source_body(
                    store,
                    passport_mapping=unsupported_legacy_request,
                    source_selection=source_selection,
                )

        raw_reads = []
        read_raw = acquisition_authority.read_selected_live_raw_source

        def count_owner_raw_read(artifact_store, ref):
            raw_reads.append(ref)
            return read_raw(artifact_store, ref)

        with monkeypatch.context() as context:
            context.setattr(
                acquisition_authority,
                "read_selected_live_raw_source",
                count_owner_raw_read,
            )
            owned_body = read_scoped_measurement_source_body(
                FileSystemCAS(store.root),
                passport_mapping=passport_mapping,
                source_selection=source_selection,
                authority=history.authority,
            )
        assert raw_reads == [active.evidence.raw_artifact_ref]
        assert owned_body == legacy_body
        assert "sha256:" + hashlib.sha256(owned_body).hexdigest() == (
            source_selection.measured_source_body_sha256
        )
        with pytest.raises(ValueError, match="scoped_occurrence_population_missing"):
            replay_scoped_measurement_occurrence(
                legacy_body,
                observation_id=row.observation.observation_id,
                source_selection=source_selection,
                unit_transform_evidence=None,
            )

        mismatched_passport = dict(passport_mapping)
        mismatched_passport["authority_entry_id"] = "acquisition-authority:sha256:" + "0" * 64
        with pytest.raises(ValueError, match="scoped_source_live_authority_unresolved"):
            read_scoped_measurement_source_body(
                FileSystemCAS(store.root),
                passport_mapping=mismatched_passport,
                source_selection=source_selection,
                authority=history.authority,
            )

        raw_ref = active.evidence.raw_artifact_ref
        assert raw_ref is not None
        actual_get = store.get_bytes

        def missing_raw(ref):
            if isinstance(ref, ArtifactRef) and artifact_ref_identity_key(
                ref
            ) == artifact_ref_identity_key(raw_ref):
                raise FileNotFoundError("test removed the selected v2 raw source")
            return actual_get(ref)

        with monkeypatch.context() as context:
            context.setattr(store, "get_bytes", missing_raw)
            with pytest.raises(
                ValueError, match="scoped_source_live_authority_replay_failed"
            ) as missing:
                read_scoped_measurement_source_body(
                    store,
                    passport_mapping=passport_mapping,
                    source_selection=source_selection,
                    authority=history.authority,
                )
        authority_failure = missing.value.__cause__
        assert isinstance(authority_failure, acquisition_authority.AcquisitionAuthorityError)
        assert isinstance(authority_failure.__cause__, FileNotFoundError)
        assert str(authority_failure.__cause__) == "test removed the selected v2 raw source"

        with pytest.raises(_AssessmentRefusal) as refused:
            catalog_read_api.materialize_activated_measurement_occurrence(
                store,
                history.overlay,
                receipt_ref=projection.receipt_ref,
                passport=active.passport,
                authority=history.authority,
                observation_id=row.observation.observation_id,
            )
        assert refused.value.code == "source_occurrence_replay_failed"
        assert str(refused.value.__cause__) == "scoped_occurrence_population_missing"
    finally:
        history.overlay.close()


def test_native_catalog_optional_methodology_is_limited_while_required_denominator_still_refuses(
    tmp_path: Path,
) -> None:
    """Exercise V05 through admitted source, selected artifacts and a fresh basis reader."""
    from polisyos.fabric.docs.ingestion import ingest_doc_bytes
    from polisyos.fabric.docs.types import DocSourceSpec

    store = FileSystemCAS(tmp_path / "cas")
    document = ingest_doc_bytes(
        cas=store,
        fact_log_root=tmp_path / "methodology-facts",
        source=DocSourceSpec(
            source_locator="repo://test/measurement-protocol/r1",
            license="test-owned",
        ),
        raw_bytes=b"Test-owned measurement protocol. Empirical validity is not established.\n",
        mime="text/plain",
    )
    document_manifest = store.get_manifest(document.raw_ref)
    methodology_ref = SelectedVariableBindingRef(
        artifact_id=document_manifest.artifact_id,
        kind=document_manifest.kind,
        media_type=document_manifest.media_type,
        manifest_profile_sha256=artifact_manifest_profile_sha256(document_manifest),
    )
    interface_ref, selected = _fixture_model_interface(store, methodology_ref=methodology_ref)
    original_ref = VariableRepresentationRef.model_validate(
        selected["tax_rate_representation"].model_dump()
    )
    original = load_variable_representation(store, original_ref)
    native_owner = make_native_multivariable_active_projections(
        tmp_path / "native-catalog",
        source_rows=[
            {
                "country_code": "UA",
                "year": 2022,
                "rate_pct": 20.0,
                "condition_json": json.dumps(
                    {
                        "population_ref": "population:country",
                        "geography_ref": "UA",
                        "jurisdiction_ref": "UA",
                        "time_period_basis": "calendar_year",
                    },
                    sort_keys=True,
                ),
            }
        ],
        variable_specs=(
            {
                "target_variable": "test.policy.income_tax_rate",
                "raw_field": "rate_pct",
                "raw_unit": "percent",
                "canonical_unit": "ratio",
                "unit_transform": "fixed_multiplicative",
                "unit_transform_ref": "fabric://units/fixed-multiplicative/v1",
                "valid_min": 0.0,
                "valid_max": 100.0,
            },
        ),
        condition_units_by_raw_field={"rate_pct": "percent"},
        artifact_store=store,
        return_selected_raw_profile=True,
    )
    try:
        projection = native_owner.projections["test.policy.income_tax_rate"]
        (row,) = projection.observations
        passport = AdmissionPassport.model_validate(
            load_verified_epoch_statement(
                store=store,
                ref=projection.passport_ref,
                expected_kind="epoch.acquisition_passport_snapshot",
            )
        )

        def persist(value: VariableRepresentation) -> VariableRepresentationRef:
            return VariableRepresentationRef.model_validate(
                store.put_json(
                    value,
                    PutOptions(
                        kind=value.ARTIFACT_KIND,
                        media_type=value.ARTIFACT_MEDIA_TYPE,
                        schema=SchemaInfo(name=value.ARTIFACT_SCHEMA_NAME, version="2.0"),
                        inputs=list(variable_representation_manifest_inputs(value)),
                    ),
                    return_selected_profile=True,
                ).model_dump()
            )

        def assess(representation_ref: VariableRepresentationRef):
            return assess_measurement_to_model_candidate(
                store,
                native_owner.overlay,
                receipt_ref=projection.receipt_ref,
                passport=passport,
                authority=native_owner.authority,
                observation_id=row.observation.observation_id,
                source_definition_ref=selected["tax_rate_definition"],
                source_representation_ref=representation_ref,
                model_interface_ref=interface_ref,
                port_id="income-tax-rate",
            )

        positive = assess(original_ref)
        assert positive.status == "candidate", positive.refusal_codes
        assert MeasurementAxis.METHODOLOGY_REF in positive.recomputed_axes
        assert positive.optional_unknown_axes == ()
        assert positive.independent_origin == positive.source_currentness == "not_established"

        missing_method_ref = persist(original.model_copy(update={"methodology_ref": None}))
        limited = assess(missing_method_ref)
        assert limited.status == "candidate", limited.refusal_codes
        assert limited.optional_unknown_axes == (MeasurementAxis.METHODOLOGY_REF,)
        assert "optional_axis_unknown:methodology_ref" in limited.limitation_codes
        assert limited.independent_origin == limited.source_currentness == "not_established"
        assert limited.correspondence_basis_ref is not None
        fresh = _fresh_correspondence_result(store, limited.correspondence_basis_ref)
        assert fresh["status"] == "candidate"
        assert fresh["optional_unknown_axes"] == ["methodology_ref"]
        assert "optional_axis_unknown:methodology_ref" in fresh["limitation_codes"]
        assert "external_empirical_origin_not_established" in fresh["limitation_codes"]

        for denominator in (
            None,
            _definition(store, "test.economy", "other_gdp_flow", "A different GDP denominator."),
            _definition(
                store, "test.fiscal", "other_revenue_flow", "A different revenue denominator."
            ),
        ):
            wrong_ref = persist(original.model_copy(update={"denominator_ref": denominator}))
            refused = assess(wrong_ref)
            assert refused.status == "refused"
            assert refused.semantic_correspondence == "not_established"
            expected = "unknown" if denominator is None else "mismatch"
            assert f"required_axis_{expected}:denominator_ref" in refused.refusal_codes
            assert refused.correspondence_basis_ref is None

        document_path, _ = store._paths(methodology_ref.artifact_id)
        original_bytes = document_path.read_bytes()
        document_path.write_bytes(b"X" + original_bytes[1:])
        try:
            refused = assess(original_ref)
            assert refused.status == "refused"
            assert refused.refusal_codes == ("selected_owner_input_invalid",)
            assert refused.correspondence_basis_ref is None
        finally:
            document_path.write_bytes(original_bytes)
        assert assess(original_ref).status == "candidate"
    finally:
        native_owner.overlay.close()


def test_active_source_scope_selects_exact_signed_rows_and_refuses_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Candidate source scope selects owner rows before any downstream row cap."""
    from polisyos.data_forge.read_api import catalog as catalog_read_api

    store = FileSystemCAS(tmp_path / "cas")
    rows = [
        {
            "country_code": "UA",
            "year": year,
            "value_raw": 0.3,
            "condition_json": json.dumps(
                {
                    "population_ref": population,
                    "geography_ref": "UA",
                    "jurisdiction_ref": "UA",
                    "time_period_basis": "calendar_year",
                },
                sort_keys=True,
            ),
        }
        for population in ("population:first", "population:second")
        for year in range(2019, 2023)
    ]
    owner = make_native_multivariable_active_projections(
        tmp_path / "owner",
        source_rows=rows,
        variable_specs=(
            {
                "target_variable": "test.policy.scoped_value",
                "raw_field": "value_raw",
                "raw_unit": "ratio",
                "canonical_unit": "ratio",
                "valid_min": 0.0,
                "valid_max": 1.0,
            },
        ),
        condition_units_by_raw_field={"value_raw": "ratio"},
        artifact_store=store,
        return_selected_raw_profile=True,
    )
    try:
        projection = owner.projections["test.policy.scoped_value"]
        passport = AdmissionPassport.model_validate(
            load_verified_epoch_statement(
                store=store,
                ref=projection.passport_ref,
                expected_kind="epoch.acquisition_passport_snapshot",
            )
        )
        first_scope = ModelInputScope(
            population_ref="population:first",
            geography_ref="UA",
            jurisdiction_ref="UA",
            period_start=date(2019, 1, 1),
            period_end=date(2022, 12, 31),
            time_role="observation_time",
            period_basis="calendar_year",
        )

        def select(scope: ModelInputScope, version: str = passport.dataset_version):
            return catalog_read_api.select_activated_measurement_scope(
                store,
                owner.overlay,
                receipt_ref=projection.receipt_ref,
                passport=passport,
                authority=owner.authority,
                requested_scope=scope,
                dataset_version=version,
            )

        first = select(first_scope)
        second = select(first_scope.model_copy(update={"population_ref": "population:second"}))
        by_id = {row.observation.observation_id: row for row in projection.observations}
        first_ids = {observation_id for observation_id, _ in first.selected_rows}
        second_ids = {observation_id for observation_id, _ in second.selected_rows}
        assert len(first_ids) == len(second_ids) == 4
        assert first_ids.isdisjoint(second_ids)
        assert {by_id[item].observation.value for item in first_ids} == {0.3}
        assert {by_id[item].observation.value for item in second_ids} == {0.3}
        assert first.selection_content_sha256 != second.selection_content_sha256
        assert first.source_selection.dataset_version == passport.dataset_version
        assert artifact_ref_identity_key(first.source_selection.source_passport_ref) == (
            artifact_ref_identity_key(projection.passport_ref)
        )
        assert artifact_ref_identity_key(first.source_selection.source_receipt_ref) == (
            artifact_ref_identity_key(projection.receipt_ref)
        )
        assert dict(first.selected_rows) == {
            item: by_id[item].row_content_sha256 for item in first_ids
        }
        selected_id = first.selected_rows[0][0]
        occurrence_ref = catalog_read_api.materialize_activated_measurement_occurrence(
            store,
            owner.overlay,
            receipt_ref=projection.receipt_ref,
            passport=passport,
            authority=owner.authority,
            observation_id=selected_id,
        )
        stored, replayed, selection = catalog_read_api.replay_selected_scoped_measurement_facts(
            FileSystemCAS(store.root), occurrence_ref
        )
        observation = by_id[selected_id].observation
        assert stored == replayed
        assert selection == first.source_selection
        assert replayed.source_scope == selection.scope_for_canonical_observation(
            country_code=observation.country_code,
            year=observation.year,
            survey_year=observation.survey_year,
            wave=observation.wave,
            condition_json=observation.condition_json,
        )

        narrowed = select(first_scope.model_copy(update={"period_start": date(2021, 1, 1)}))
        assert len(narrowed.selected_rows) == 2
        assert {observation_id for observation_id, _ in narrowed.selected_rows} < first_ids
        with pytest.raises(ValueError, match="measurement_scope_dataset_version_mismatch"):
            select(first_scope, "wrong-version")
        with pytest.raises(ValueError, match="measurement_scope_no_matching_observations"):
            select(first_scope.model_copy(update={"population_ref": "population:absent"}))
        with pytest.raises(ValueError, match="measurement_scope_time_not_supported"):
            select(first_scope.model_copy(update={"period_start": date(2019, 2, 1)}))
        with pytest.raises(ValueError, match="measurement_scope_invalid"):
            select(first_scope.model_copy(update={"period_start": date(2023, 1, 1)}))
        with pytest.raises(ValueError, match="scoped_occurrence_population_missing"):
            first.source_selection.scope_for_canonical_observation(
                country_code="UA",
                year=2020,
                survey_year=None,
                wave=None,
                condition_json='{"unit":"ratio","jurisdiction_ref":"UA",'
                '"time_period_basis":"calendar_year"}',
            )

        # Keep the previous selected-manifest refusal code when factoring the
        # source mapping out of the existing occurrence producer.
        from polisyos.data_forge.domains.catalog.knowledge import (
            measurement_binding as owner_module,
        )
        from polisyos.data_forge.domains.catalog.knowledge.measurement_binding import (
            _materialize_occurrence,
        )

        materialize_inputs = {
            "store": store,
            "projection": projection,
            "observation": observation,
            "observation_content_sha256": by_id[selected_id].row_content_sha256,
            "receipt_ref": projection.receipt_ref,
            "passport": passport,
            "expected_transform": observation.unit_transform_evidence,
        }

        def fail_boundary(*_args, **_kwargs):
            raise ValueError("controlled_boundary_parse_invalid")

        with monkeypatch.context() as control:
            control.setattr(owner_module.epoch, "load_verified_epoch_statement", fail_boundary)
            with pytest.raises(ValueError, match="controlled_boundary_parse_invalid") as refusal:
                _materialize_occurrence(**materialize_inputs)
            assert type(refusal.value) is ValueError

        def fail_source_mapping(*_args, **_kwargs):
            raise ValueError("controlled_source_mapping_invalid")

        with monkeypatch.context() as control:
            control.setattr(
                owner_module, "scoped_source_selection_from_passport_mapping", fail_source_mapping
            )
            with pytest.raises(
                _AssessmentRefusal, match="source_occurrence_replay_failed"
            ) as refusal:
                _materialize_occurrence(**materialize_inputs)
            assert str(refusal.value.__cause__) == "controlled_source_mapping_invalid"

        def fail_late_read(*_args, **_kwargs):
            raise _AssessmentRefusal("controlled_late_source_refusal")

        with monkeypatch.context() as control:
            control.setattr(owner_module, "read_scoped_measurement_source_body", fail_late_read)
            with pytest.raises(
                _AssessmentRefusal, match="source_occurrence_replay_failed"
            ) as refusal:
                _materialize_occurrence(**materialize_inputs)
            assert str(refusal.value.__cause__) == "controlled_late_source_refusal"

        boundary_ref = passport.semantic_boundary_candidate_ref
        assert boundary_ref.manifest_profile_sha256 is not None
        boundary_manifest = store._member_path(
            ArtifactID.model_validate(boundary_ref.artifact_id),
            "manifest",
            boundary_ref.manifest_profile_sha256,
        )
        boundary_bytes = boundary_manifest.read_bytes()
        boundary_manifest.unlink()
        try:
            with pytest.raises(_AssessmentRefusal, match="selected_manifest_unavailable"):
                _materialize_occurrence(**materialize_inputs)
        finally:
            boundary_manifest.write_bytes(boundary_bytes)

        source_blob = store._member_path(
            ArtifactID.model_validate(passport.raw_artifact_id), "blob", None
        )
        source_bytes = source_blob.read_bytes()
        source_blob.unlink()
        try:
            with pytest.raises(
                catalog_read_api.OverlayAdmissionError, match="raw_cas_evidence_unresolved"
            ):
                select(first_scope)
        finally:
            source_blob.write_bytes(source_bytes)
        assert select(first_scope) == first
    finally:
        owner.overlay.close()
