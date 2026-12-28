from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import NoReturn

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactStore,
    CoreJSONArtifactStore,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.ir_adapter import matches_artifact_store_protocol
from polisyos.core.artifacts.manifest import InputRef, SchemaInfo, WarningRecord
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import ModelStateResourceLimits
from polisyos.core.contracts.fabric import DataSnapshot
from polisyos.core.contracts.foundry import CompileRequest
from polisyos.core.registry import build_default_registry_bundle, build_registry_bundle
from polisyos.fabric.connectors.resilience.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
)
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.ir.analytics.interventions import (
    InterventionContext,
    NodeIntervention,
    QueryTarget,
    VariableAssignment,
    identification_plan_for_intervention,
)
from polisyos.ir.governance.policy_spec import InterventionSpec, PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.ir.governance.selector_expr import SelectorPredicate
from polisyos.ir.kernel import (
    DEFAULT_MECHANISM_REGISTRY,
    DEFAULT_MERGE_RULE_REGISTRY,
    DEFAULT_METRIC_REGISTRY,
    DEFAULT_SELECTOR_FIELD_REGISTRY,
    DEFAULT_SLOT_REGISTRY,
    DEFAULT_UNITS_REGISTRY,
    ConstraintRegistry,
    SlotKind,
    SlotRegistry,
    SlotScope,
    SlotSpec,
    SlotValueType,
)
from polisyos.ir.kernel.merge_rules import MergeRuleRef
from polisyos.ir.kernel.units import UnitRef
from polisyos.ir.linker import link_trinity
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.ir.registry.registry_fragments import RegistryBundle
from polisyos.ir.trinity import TrinityBundle
from polisyos.runtime.http.resilience import BlockingDependencyGuard, GuardedDependencyProxy
from polisyos.runtime.quality.intervention_atom_binding import (
    build_intervention_atom_binding,
    intervention_atom_target_selector_ref,
)
from polisyos.runtime.quality.joint_simulation_horizon import (
    EnginePlan,
    HorizonSpec,
    JointSimulationRequest,
    bind_world_model_observation_to_ncm_evidence,
)
from polisyos.runtime.quality.n5_modelwise_program_comparison import _read_slots
from polisyos.runtime.quality.substrate_registry import (
    SubstrateCoverage,
    SubstrateLayer,
    SubstrateRegistration,
    SubstrateRegistry,
    SubstrateSchemaRegime,
    SubstrateTrustTier,
    load_substrate_registry,
    persist_substrate_registry,
    register_substrate_entry,
)
from polisyos.runtime.quality.world_model_record import (
    BranchMode,
    SkgCausalPriorRef,
    WorldModelLimitations,
    WorldModelRecord,
    WorldModelRecordError,
    build_world_model_record,
    consume_world_model_record_for_simulation,
    load_world_model_record,
    persist_world_model_record,
    resolve_intervention_atom_world_binding,
    world_model_artifact_views,
    world_model_record_content_hash,
)
from tests._helpers.world_model_record import (
    FABRIC_PAYLOAD,
    _build_record,
    _data_snapshot_ref,
    _fabric_ref,
    _model_spec,
    _skg_ref,
    _substrate_registry,
    _write_data_forge_binding,
    _write_fabric_world_snapshot,
)

SNAPSHOT_ID = "snapshot-2026-05-24"
_MODEL_SCALAR_SLOT = "finance.cash_stock"


def _model_scalar_registry(
    store: FileSystemCAS,
    *,
    slot_id: str = _MODEL_SCALAR_SLOT,
    slot_ids: tuple[str, ...] = (),
):
    """Extend the default slot registry with selected generic scalar stocks."""

    slots = {
        **DEFAULT_SLOT_REGISTRY.slots,
        **{
            selected_slot_id: SlotSpec(
                slot_id=selected_slot_id,
                scope=SlotScope.GLOBAL,
                value_type=SlotValueType.DECIMAL,
                unit=UnitRef(unit_id="usd"),
                kind=SlotKind.STOCK,
                merge_rule=MergeRuleRef(rule_id="sum"),
                dtype="float32",
                shape=[],
            )
            for selected_slot_id in (slot_ids or (slot_id,))
        },
    }
    return build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots=slots),
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=DEFAULT_MECHANISM_REGISTRY,
        constraint_registry=ConstraintRegistry(constraints={}),
        selector_field_registry=DEFAULT_SELECTOR_FIELD_REGISTRY,
        metric_registry=DEFAULT_METRIC_REGISTRY,
        units_registry=DEFAULT_UNITS_REGISTRY,
        return_selected_profile=True,
    )


def _model_scalar_source_ref(
    store: FileSystemCAS,
    *,
    data_snapshot_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
) -> ArtifactRef:
    """Persist an explicit source candidate bound to one data and registry view."""

    return store.put_json(
        {"candidate_values": {_MODEL_SCALAR_SLOT: "125.5"}},
        PutOptions(
            kind="test.model_scalar_state_source",
            media_type="application/json",
            schema=SchemaInfo(name="test.ModelScalarStateSource", version="1.0"),
            inputs=[
                input_ref_from_artifact_ref(
                    data_snapshot_ref,
                    role="model_scalar_state_data_snapshot",
                ),
                input_ref_from_artifact_ref(
                    registry_bundle_ref,
                    role="model_scalar_state_registry_bundle",
                ),
            ],
        ),
        return_selected_profile=True,
    )


def _model_scalar_initial_snapshot(
    store: FileSystemCAS,
    *,
    data_snapshot_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
    source_ref: ArtifactRef,
    initial_value: Decimal | None,
    slot_ids: tuple[str, ...] = (_MODEL_SCALAR_SLOT,),
    limits: ModelStateResourceLimits | None = None,
) -> ArtifactRef:
    """Persist a scalar state over Foundry's exact selected input-bound base state."""

    from polisyos.foundry import bind_model_state, write_model_scalar_state_slot
    from polisyos.foundry.data_plane import build_input_bindings
    from polisyos.foundry.execute import load_state_snapshot, put_state_snapshot

    bindings = build_input_bindings(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry_bundle_ref,
        rules=[],
        notes=[f"world_model_record_snapshot_id:{SNAPSHOT_ID}"],
        return_selected_profile=True,
    )
    base_state = load_state_snapshot(store, snapshot_ref=bindings.bound_state_snapshot_ref)
    selected_state = bind_model_state(
        base_state,
        selected_registry_bundle_ref=registry_bundle_ref,
        store=store,
        slot_ids=slot_ids,
        limits=limits,
    )
    assert selected_state.layout is not None
    if initial_value is not None:
        for slot_id in slot_ids:
            selected_state = write_model_scalar_state_slot(
                selected_state,
                slot_id=slot_id,
                value=float(initial_value),
                selected_registry_bundle_ref=registry_bundle_ref,
                selected_layout_sha256=selected_state.layout.layout_sha256,
                limits=limits,
            )
    return put_state_snapshot(
        store,
        state=selected_state,
        step=int(base_state.step),
        inputs=[
            input_ref_from_artifact_ref(
                bindings.bound_state_snapshot_ref,
                role="model_scalar_state_base_snapshot",
            ),
            input_ref_from_artifact_ref(source_ref, role="model_scalar_state_source"),
        ],
        return_selected_profile=True,
        limits=limits,
    )


def test_foundry_execute_facade_preserves_state_path_error_identity() -> None:
    from importlib import import_module
    from types import SimpleNamespace

    from polisyos.foundry.methods.exceptions import (
        StatePathTraversalError as CanonicalStatePathTraversalError,
    )

    execute = import_module("polisyos.foundry.execute")
    assert "StatePathTraversalError" in execute.__all__
    assert execute.StatePathTraversalError is CanonicalStatePathTraversalError
    state = SimpleNamespace(snapshot_id=SNAPSHOT_ID)
    assert execute.get_state_path(state, "snapshot_id") == SNAPSHOT_ID
    with pytest.raises(execute.StatePathTraversalError) as caught:
        execute.get_state_path(state, "missing_slot")
    assert type(caught.value) is CanonicalStatePathTraversalError


def _future_substrate_registration() -> SubstrateRegistration:
    return SubstrateRegistration(
        source_id="acquisition:test_future_source",
        family_id="future_observation_family",
        layer=SubstrateLayer.L4,
        coverage=SubstrateCoverage(
            coverage_score=0.42,
            coverage_kind="acquisition_receipt.coverage",
            coverage_rule_ref="receipt://acquisition/test-future-source#coverage",
        ),
        trust_tier=SubstrateTrustTier(
            tier="weak_anchor",
            trust_cap=0.25,
            trust_multiplier=0.6,
            min_coverage=0.0,
            max_coverage=1.0,
            authority_ref="repo://l5/measurement_registry.json#/trust_tiers/weak_anchor",
        ),
        identification_mode="bounds_only",
        schema_regime=SubstrateSchemaRegime(
            schema_regime_id="ukraine_schema_v2",
            authority_ref="repo://l5/schema_regime_registry.json#/regimes/ukraine_schema_v2",
            effective_start="2022-02-01",
            boundary_buffer_periods=1,
            source_version="2.0",
        ),
        data_version="future-source-v1",
        snapshot_id=SNAPSHOT_ID,
        source_snapshot_id=SNAPSHOT_ID,
        provenance_refs=("receipt://acquisition/test-future-source",),
        authority_refs=("repo://l5/measurement_registry.json",),
    )


def test_candidate_scenario_wmr_projection_keeps_limited_uncalibrated_model(
    tmp_path: Path,
) -> None:
    """WMRv2 retains owner-issued selected NCM views and preserves V1 history."""
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.ir.analytics.ncm import candidate_ncm_spec_from_declaration
    from polisyos.pdc import (
        WORLD_MODEL_RECORD_SCHEMA_V2_VERSION,
        gy_content_hash,
        serialize_world_model_record_for_storage,
    )
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateScenarioN5Config,
        CandidateScenarioSetToRule,
        CandidateSimulationContextInputs,
        CandidateSimulationScenarioProfile,
        CandidateSimulationSyntheticModelDeclarationV1,
        candidate_simulation_profile_ref,
    )
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.joint_simulation_horizon import HorizonSpec
    from polisyos.runtime.quality.world_model_record import (
        derive_candidate_scenario_world_model_record,
        world_model_artifact_views,
        world_model_record_content_hash,
    )

    def legacy_snapshot(store: FileSystemCAS):
        return _data_snapshot_ref(store, return_selected_profile=False)

    store, result, _model_spec, _registry_ref = _build_record(
        tmp_path, data_snapshot_factory=legacy_snapshot
    )
    original_v1_payload = store.get_bytes(result.record_ref)

    def rehash_record(record: WorldModelRecord, **updates: object) -> WorldModelRecord:
        draft = record.model_copy(
            update={
                **updates,
                "world_model_record_id": "world_model_record_0000000000000000",
                "content_hash": "sha256:" + "0" * 64,
            }
        )
        content_hash = world_model_record_content_hash(draft)
        return WorldModelRecord.model_validate(
            {
                **draft.model_dump(mode="json"),
                "world_model_record_id": (
                    "world_model_record_" + content_hash.removeprefix("sha256:")[:16]
                ),
                "content_hash": content_hash,
            }
        )

    base_record = rehash_record(result.record, authority_status="limited")
    assert base_record.schema_version != WORLD_MODEL_RECORD_SCHEMA_V2_VERSION
    assert base_record.artifact_views is None
    base_v1_storage = serialize_world_model_record_for_storage(base_record)

    context_inputs = CandidateSimulationContextInputs(
        substrate_registry=_substrate_registry(),
        selected_registry_entry_hashes=(),
        world_model_record=base_record,
    )
    rule = CandidateScenarioSetToRule(
        operator_kind="set_to",
        parameter_id="income",
        target_world_slot="agents.income",
        unit_id="score",
        minimum=0,
        maximum=1,
    )
    n5 = CandidateScenarioN5Config(
        budget_ref="budget://world-model-record/selected-ncm",
        horizon=HorizonSpec(start=0, end=0, step=1),
        baseline_state={"agents.income": 2.0, "firm_survival": 10.0},
    )
    limitations = (
        "scenario_only",
        "real_profile_not_established",
        "real_time_not_established",
        "grounding_not_established",
        "s8_blocked",
        "n9_not_admitted",
    )

    def profile_and_declaration(label: str):
        profile_fields = {
            "schema_version": "policyos.runtime.candidate_simulation_profile.v2",
            "profile_id": f"test.world-model-record.{label}",
            "profile_selection_ref": gy_content_hash(
                {"fixture": "candidate-ncm-profile", "label": label}
            ),
            "context_inputs": context_inputs,
            "rule": rule,
            "n5": n5,
            "limitations": limitations,
        }
        profile_draft = CandidateSimulationScenarioProfile.model_construct(
            **profile_fields,
            content_hash="sha256:" + "0" * 64,
        )
        profile = CandidateSimulationScenarioProfile.model_validate(
            {
                **profile_fields,
                "content_hash": gy_content_hash(
                    profile_draft.model_dump(mode="json", exclude={"content_hash"})
                ),
            }
        )
        declaration_fields = {
            "schema_version": (
                "policyos.runtime.candidate_simulation.synthetic_model_declaration.v1"
            ),
            "profile_config_ref": candidate_simulation_profile_ref(profile),
            "profile_content_hash": profile.content_hash,
            "profile_selection_ref": profile.profile_selection_ref,
            "target_world_slot": rule.target_world_slot,
            "outcome_variable": "firm_survival",
            "target_unit_id": rule.unit_id,
            "outcome_unit_id": "score",
            "target_baseline": 2.0,
            "outcome_baseline": 10.0,
            "outcome_per_target_unit": 3.0,
            "outcome_noise_stddev": 0.01,
            "assumption": "declared_candidate_scm_not_empirically_grounded",
        }
        declaration_draft = CandidateSimulationSyntheticModelDeclarationV1.model_construct(
            **declaration_fields,
            content_hash="sha256:" + "0" * 64,
        )
        declaration = CandidateSimulationSyntheticModelDeclarationV1.model_validate(
            {
                **declaration_fields,
                "content_hash": gy_content_hash(
                    declaration_draft.model_dump(mode="json", exclude={"content_hash"})
                ),
            }
        )
        return profile, declaration

    selected_profile, selected_declaration = profile_and_declaration("selected")
    sibling_profile, sibling_declaration = profile_and_declaration("sibling")
    repository = GenerationSourceRepository(store)
    tenant_id = "tenant-world-model-record"
    cell_id = "cell-world-model-record"
    job_id = "job-world-model-record"
    run_id = "run-world-model-record"
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        selected_declaration_ref = repository.persist_candidate_model_declaration(
            declaration=selected_declaration,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        sibling_declaration_ref = repository.persist_candidate_model_declaration(
            declaration=sibling_declaration,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        selected_ncm = candidate_ncm_spec_from_declaration(selected_declaration)
        sibling_ncm = candidate_ncm_spec_from_declaration(sibling_declaration)
        selected_ncm_ref = repository.persist_candidate_ncm_selected_view(
            ncm_spec=selected_ncm,
            declaration_ref=selected_declaration_ref,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            profile_content_hash=selected_profile.content_hash,
        )
        sibling_ncm_ref = repository.persist_candidate_ncm_selected_view(
            ncm_spec=sibling_ncm,
            declaration_ref=sibling_declaration_ref,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            profile_content_hash=sibling_profile.content_hash,
        )

    assert selected_ncm.model_dump(mode="json") == sibling_ncm.model_dump(mode="json")
    assert selected_ncm_ref.artifact_id == sibling_ncm_ref.artifact_id
    assert selected_ncm_ref.manifest_profile_sha256 is not None
    assert sibling_ncm_ref.manifest_profile_sha256 is not None
    assert selected_ncm_ref.manifest_profile_sha256 != sibling_ncm_ref.manifest_profile_sha256
    assert store.get_manifest(selected_ncm_ref).inputs[0].artifact_id == (
        selected_declaration_ref.artifact_id
    )
    assert store.get_manifest(sibling_ncm_ref).inputs[0].artifact_id == (
        sibling_declaration_ref.artifact_id
    )

    declaration_hash = selected_declaration.content_hash
    derived = derive_candidate_scenario_world_model_record(
        base_record,
        ncm_artifact_ref=selected_ncm_ref,
        declaration_content_hash=declaration_hash,
    )

    assert result.record.simulation_model_ref.ncm_refs == ()
    assert derived.schema_version == WORLD_MODEL_RECORD_SCHEMA_V2_VERSION
    assert world_model_artifact_views(derived).ncm_refs == (selected_ncm_ref,)
    assert derived.simulation_model_ref.ncm_refs == (str(selected_ncm_ref.artifact_id),)
    assert derived.authority_status == "limited"
    assert derived.simulation_model_ref.calibrated is False
    assert derived.simulation_model_ref.calibration_ref is None
    assert derived.simulation_model_ref.fidelity_level == "declared_candidate_scenario"
    assert any(
        item.get("declaration_content_hash") == declaration_hash
        and item.get("status") == "candidate_only_not_empirically_grounded"
        for item in derived.simulation_model_ref.assumptions
    )
    assert derived.content_hash == world_model_record_content_hash(derived)
    assert derived.world_model_record_id == (
        "world_model_record_" + derived.content_hash.removeprefix("sha256:")[:16]
    )

    repeated = derive_candidate_scenario_world_model_record(
        derived,
        ncm_artifact_ref=selected_ncm_ref,
        declaration_content_hash=declaration_hash,
    )
    assert world_model_artifact_views(repeated).ncm_refs == (selected_ncm_ref,)
    sibling = derive_candidate_scenario_world_model_record(
        derived,
        ncm_artifact_ref=sibling_ncm_ref,
        declaration_content_hash=sibling_declaration.content_hash,
    )
    assert world_model_artifact_views(sibling).ncm_refs == (
        selected_ncm_ref,
        sibling_ncm_ref,
    )
    assert sibling.simulation_model_ref.ncm_refs == (
        str(selected_ncm_ref.artifact_id),
        str(sibling_ncm_ref.artifact_id),
    )
    assert serialize_world_model_record_for_storage(base_record) == base_v1_storage
    assert store.get_bytes(result.record_ref) == original_v1_payload
    assert result.record.artifact_views is None

    with pytest.raises(WorldModelRecordError, match="basis_not_limited"):
        derive_candidate_scenario_world_model_record(
            result.record,
            ncm_artifact_ref=selected_ncm_ref,
            declaration_content_hash=declaration_hash,
        )
    with pytest.raises(WorldModelRecordError, match="ncm_view_invalid"):
        derive_candidate_scenario_world_model_record(
            base_record,
            ncm_artifact_ref=selected_ncm_ref.model_copy(update={"kind": "core.registry_bundle"}),
            declaration_content_hash=declaration_hash,
        )
    legacy_ncm_base = rehash_record(
        base_record,
        simulation_model_ref=base_record.simulation_model_ref.model_copy(
            update={"ncm_refs": ("legacy:ncm",)}
        ),
    )
    with pytest.raises(WorldModelRecordError, match="basis_ncm_ref_not_cas"):
        derive_candidate_scenario_world_model_record(
            legacy_ncm_base,
            ncm_artifact_ref=selected_ncm_ref,
            declaration_content_hash=declaration_hash,
        )


def _build_record_with_substrate_registry_ref(
    tmp_path: Path,
    *,
    bound_registry: SubstrateRegistry | None = None,
    persisted_registry: SubstrateRegistry | None = None,
    supplied_ref: object | None = None,
):
    store = FileSystemCAS(tmp_path / "cas")
    _write_fabric_world_snapshot(tmp_path)
    data_snapshot_ref = _data_snapshot_ref(store)
    registry_bundle = build_default_registry_bundle(store)
    model_spec = _model_spec(data_snapshot_ref, registry_bundle.bundle_ref)
    bound = bound_registry or _substrate_registry()
    persisted = persisted_registry or bound
    persisted_ref = persist_substrate_registry(store, persisted)
    registry_ref = persisted_ref if supplied_ref is None else supplied_ref
    result = build_world_model_record(
        store,
        fabric_world_ref=_fabric_ref(tmp_path),
        data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
        data_snapshot_ref=data_snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=_skg_ref(tmp_path),
        substrate_registry=bound,
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=("agents.income", "government.balance"),
        producer_ref="test.world_model_record_builder",
        required_substrate_families=("firm_fundamentals",),
        substrate_registry_artifact_ref=registry_ref,
    )
    return store, result, persisted_ref


def _build_record_with_fabric_node(
    tmp_path: Path,
    *,
    node_id: str | None,
    include_as_of_facts: bool = True,
    fact_valid_time: str = "2026-05-24T00:00:00Z",
    fact_tx_time: str = "2026-05-24T12:00:00Z",
    as_of_valid_time: str | None = "2026-05-24T00:00:00+00:00",
    as_of_tx_time: str | None = "2026-05-24T12:00:00+00:00",
):
    store = FileSystemCAS(tmp_path / "cas")
    _write_fabric_world_snapshot(
        tmp_path,
        node_id=node_id,
        include_as_of_facts=include_as_of_facts,
        fact_valid_time=fact_valid_time,
        fact_tx_time=fact_tx_time,
    )
    data_snapshot_ref = _data_snapshot_ref(store)
    registry_bundle = build_default_registry_bundle(store)
    model_spec = _model_spec(data_snapshot_ref, registry_bundle.bundle_ref)
    return build_world_model_record(
        store,
        fabric_world_ref=_fabric_ref(
            tmp_path,
            as_of_valid_time=as_of_valid_time,
            as_of_tx_time=as_of_tx_time,
        ),
        data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
        data_snapshot_ref=data_snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=_skg_ref(tmp_path),
        substrate_registry=_substrate_registry(),
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=("agents.income", "government.balance"),
        producer_ref="test.world_model_record_builder",
        required_substrate_families=("firm_fundamentals",),
    )


def _compile_smoke_plan(store: FileSystemCAS, model_spec: ModelSpec, registry_bundle_ref: object):
    intervention = InterventionSpec(
        intervention_id="tax_cut",
        kind="income_tax",
        target=SelectorPredicate(field="id", operator=SelectorOperator.EQUALS, value="all"),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={"rate": Decimal("0.1")},
    )
    trinity = TrinityBundle(
        problem_frame=ProblemFrame(problem_id="problem_world_smoke", domain=ProblemDomain.FISCAL),
        policy_spec=PolicySpec(policy_id="policy_world_smoke", interventions=[intervention]),
        model_spec=model_spec,
    )
    trinity_ref = store.put_json(
        trinity,
        PutOptions(
            kind="ir.trinity_bundle",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.TrinityBundle", version=trinity.schema_version),
        ),
    )
    compiled = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=trinity_ref,
            registry_bundle_ref=registry_bundle_ref,
        ),
    )
    assert compiled.ok
    assert compiled.exec_plan_ref is not None
    return compiled.exec_plan_ref


def _atom_for_record(record: WorldModelRecord):
    intervention = InterventionSpec(
        intervention_id="credit_access_subsidy",
        kind="tax_subsidy",
        target=SelectorPredicate(field="id", operator=SelectorOperator.EQUALS, value="all"),
        schedule=ScheduleSpec(start_step=0, duration_steps=4),
        params={"rate": Decimal("0.20")},
        priority=1,
        target_population_type="wartime_msme",
        target_sector_ids=["manufacturing"],
        target_region_ids=["UA-30"],
    )
    bundle = TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id="problem_ua_msme_credit", domain=ProblemDomain.FISCAL
        ),
        policy_spec=PolicySpec(
            policy_id="policy_ua_msme_credit",
            problem_frame_ref="sha256:" + "a" * 64,
            interventions=[intervention],
        ),
        model_spec=ModelSpec(model_id="model_ua_msme", data_snapshot_ref="sha256:" + "b" * 64),
    )
    linked_bundle, report = link_trinity(
        bundle,
        RegistryBundle(
            mechanisms=DEFAULT_MECHANISM_REGISTRY,
            slots=DEFAULT_SLOT_REGISTRY,
            merge_rules=DEFAULT_MERGE_RULE_REGISTRY,
            selector_fields=DEFAULT_SELECTOR_FIELD_REGISTRY,
            units=DEFAULT_UNITS_REGISTRY,
            metrics=DEFAULT_METRIC_REGISTRY,
            constraints=ConstraintRegistry(constraints={}),
        ),
    )
    assert report.ok
    causal = NodeIntervention(
        assignments=(
            VariableAssignment(variable="agents.income", value_expr="income + subsidy(rate)"),
        )
    )
    return build_intervention_atom_binding(
        problem_frame_ref="sha256:" + "a" * 64,
        policy_spec_ref="sha256:" + "c" * 64,
        intervention=intervention,
        linked_intervention=linked_bundle.bindings.interventions[0],
        causal_intervention=causal,
        query_target=QueryTarget(
            outcome_variables=("firm_survival",),
            conditioning=("baseline_credit_access",),
            functional="average_treatment_effect",
        ),
        identification_plan=identification_plan_for_intervention(causal),
        causal_context=InterventionContext(
            source_domain="observed_ua_msme_panel",
            target_domain="wartime_msme",
            selection_diagram_ref=intervention_atom_target_selector_ref(intervention),
            available_data_refs=("data_snapshot:ua_msme_credit_panel",),
        ),
        world_model_record_ref=record.world_model_record_id,
        producer_ref="test.intervention_atom",
        provenance_refs=("trinity_bundle:policy_ua_msme_credit", "proof_kernel:node_do_income"),
        operator_proof_type_map={"tax_subsidy": "node"},
        estimand_metric_id="msme_survival_rate",
        estimand_unit_id="ratio",
    )


def test_world_model_record_builds_bound_global_state_and_executes_smoke(tmp_path: Path) -> None:
    store, built, model_spec, registry_bundle_ref = _build_record(tmp_path)
    exec_plan_ref = _compile_smoke_plan(store, model_spec, registry_bundle_ref)

    simulation_input = consume_world_model_record_for_simulation(built.record)
    exec_result = execute_foundry(
        store,
        simulation_input.to_execute_request(exec_plan_ref=exec_plan_ref),
    )

    # Current Core writers supply selected profiles, which the WMR v2 retains.
    assert built.record.schema_version == "policyos.runtime.world_model_record.v2"
    assert built.record.artifact_views is not None
    selected_data = built.record.artifact_views.data_snapshot_ref
    assert selected_data.manifest_profile_sha256 is not None
    assert store.verify(selected_data).ok
    assert built.record.world_model_record_id.startswith("world_model_record_")
    assert built.record.content_hash.startswith("sha256:")
    assert built.record.branch_mode is BranchMode.OBSERVED
    assert built.record.substrate_registry_ref.substrate_version_id.startswith("substrate_version_")
    assert built.record.substrate_registry_ref.resolved_entries[0].family_id == (
        "firm_fundamentals"
    )
    assert built.record.substrate_registry_ref.resolved_entries[0].trust_tier == (
        "authoritative_partial_coverage"
    )
    assert built.bound_global_state.__class__.__name__ == "GlobalState"
    assert built.record.foundry_binding_ref.input_bindings_ref == str(
        built.input_bindings_ref.artifact_id
    )
    assert exec_result.ok is True
    assert exec_result.simulation_result_ref is not None


def test_registered_global_scalar_candidate_reopens_through_ncm_and_n5(
    tmp_path: Path,
) -> None:
    """Reopen one explicit source-bound scalar through WMR, NCM, and N5 consumers."""
    from polisyos.core.contracts import StateSnapshotRef
    from polisyos.foundry import read_model_scalar_state_slot
    from polisyos.foundry.execute import load_bound_model_state_snapshot
    from polisyos.ir.analytics.ncm import NCMSpec

    store = FileSystemCAS(tmp_path / "cas")
    _write_fabric_world_snapshot(tmp_path)
    data_snapshot_ref = _data_snapshot_ref(store)
    registry = _model_scalar_registry(store)
    source_ref = _model_scalar_source_ref(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
    )
    initial_snapshot_ref = _model_scalar_initial_snapshot(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
        source_ref=source_ref,
        initial_value=Decimal("125.5"),
    )
    substrate = _substrate_registry()
    substrate_ref = persist_substrate_registry(store, substrate)
    model_spec = _model_spec(data_snapshot_ref, registry.bundle_ref)

    built = build_world_model_record(
        store,
        fabric_world_ref=_fabric_ref(tmp_path),
        data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
        data_snapshot_ref=data_snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=_skg_ref(tmp_path),
        substrate_registry=substrate,
        substrate_registry_artifact_ref=substrate_ref,
        registry_bundle_artifact_ref=registry.bundle_ref,
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=(_MODEL_SCALAR_SLOT,),
        producer_ref="test.registered_model_scalar_candidate",
        candidate_only=True,
        limitations=WorldModelLimitations(
            admissibility_blockers=("controlled_candidate_scalar_source",)
        ),
        model_scalar_state_slot_ids=(_MODEL_SCALAR_SLOT,),
        model_scalar_state_initial_snapshot_ref=initial_snapshot_ref,
        model_scalar_state_source_ref=source_ref,
        return_selected_profile=True,
    )

    assert built.record.authority_status == "limited"
    assert "model_scalar_initial_state_semantic_grounding_not_established" in (
        built.record.limitations.admissibility_blockers
    )
    assert built.record.artifact_views is not None
    views = world_model_artifact_views(built.record)
    assert artifact_ref_identity_key(views.bound_state_snapshot_ref) == artifact_ref_identity_key(
        initial_snapshot_ref
    )
    snapshot_ref = StateSnapshotRef.model_validate(views.bound_state_snapshot_ref.model_dump())
    bound = load_bound_model_state_snapshot(store, snapshot_ref=snapshot_ref)
    assert bound.layout is not None
    assert bound.layout.registry_bundle_ref == views.registry_bundle_ref
    assert (
        float(
            read_model_scalar_state_slot(
                bound,
                slot_id=_MODEL_SCALAR_SLOT,
                selected_registry_bundle_ref=views.registry_bundle_ref,
                selected_layout_sha256=bound.layout.layout_sha256,
            )
        )
        == 125.5
    )
    assert _read_slots(
        store,
        built.record,
        snapshot_ref,
        (_MODEL_SCALAR_SLOT,),
    ) == {_MODEL_SCALAR_SLOT: 125.5}

    request = JointSimulationRequest(
        world_model_record_ref=built.record.world_model_record_id,
        world_model_record=built.record,
        intervention_atoms=(_atom_for_record(built.record),),
        selected_outcomes=("firm_survival",),
        horizon=HorizonSpec(start=0, end=1, step=1),
        engine_plan=(
            EnginePlan(
                engine_kind="ncm_parallel_worlds",
                objective_ref="objective://candidate-global-scalar",
                ncm_spec=NCMSpec(
                    endogenous_vars=["cash", "firm_survival"],
                    is_acyclic=True,
                    independence_model="dag_markov",
                    fit_method="candidate_local",
                ),
                variable_map={_MODEL_SCALAR_SLOT: "cash"},
            ),
        ),
        baseline_state={"cash": 0.0, "firm_survival": 1.0},
    )
    observed = bind_world_model_observation_to_ncm_evidence(
        store,
        request,
        target_slot_id=_MODEL_SCALAR_SLOT,
        source_unit="usd",
    )
    assert observed.evidence_state is not None
    assert observed.evidence_state[_MODEL_SCALAR_SLOT] == 125.5
    assert len(observed.observed_world_slot_inputs) == 1
    observed_slot = observed.observed_world_slot_inputs[0]
    assert observed_slot.schema_version == "policyos.runtime.ncm_observed_world_slot_input.v2"
    assert observed_slot.state_path is None
    assert artifact_ref_identity_key(
        observed_slot.model_state_layout_ref
    ) == artifact_ref_identity_key(bound.layout_ref)
    assert (
        observed_slot.model_state_slot_spec_sha256
        == bound.layout.slot(_MODEL_SCALAR_SLOT).slot_spec_sha256
    )


def test_world_model_record_admits_513_scalar_slots_under_selected_profile(
    tmp_path: Path,
) -> None:
    """WMR selects v2 and N5 reopens it only with adequate trusted limits."""
    from polisyos.core.contracts import StateSnapshotRef
    from polisyos.foundry.execute import SnapshotStateLayoutError, load_bound_model_state_snapshot

    slot_ids = tuple(f"finance.cash_stock_{index:03d}" for index in range(513))
    limits = ModelStateResourceLimits(
        max_layout_slots=600,
        max_seed_slots=600,
        max_layout_payload_bytes=512 * 1024,
        max_layout_json_nodes=16_384,
    )
    store = FileSystemCAS(tmp_path / "cas")
    _write_fabric_world_snapshot(tmp_path)
    data_snapshot_ref = _data_snapshot_ref(store)
    registry = _model_scalar_registry(store, slot_ids=slot_ids)
    source_ref = _model_scalar_source_ref(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
    )
    initial_snapshot_ref = _model_scalar_initial_snapshot(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
        source_ref=source_ref,
        initial_value=Decimal("125.5"),
        slot_ids=slot_ids,
        limits=limits,
    )
    substrate = _substrate_registry()
    substrate_ref = persist_substrate_registry(store, substrate)
    built = build_world_model_record(
        store,
        fabric_world_ref=_fabric_ref(tmp_path),
        data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
        data_snapshot_ref=data_snapshot_ref,
        model_spec=_model_spec(data_snapshot_ref, registry.bundle_ref),
        skg_causal_prior_ref=_skg_ref(tmp_path),
        substrate_registry=substrate,
        substrate_registry_artifact_ref=substrate_ref,
        registry_bundle_artifact_ref=registry.bundle_ref,
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=slot_ids,
        producer_ref="test.registered_model_scalar_layout_v2",
        candidate_only=True,
        limitations=WorldModelLimitations(
            admissibility_blockers=("controlled_candidate_scalar_source",)
        ),
        model_scalar_state_slot_ids=slot_ids,
        model_scalar_state_initial_snapshot_ref=initial_snapshot_ref,
        model_scalar_state_source_ref=source_ref,
        return_selected_profile=True,
        limits=limits,
    )

    views = world_model_artifact_views(built.record)
    reopened = load_bound_model_state_snapshot(
        store,
        snapshot_ref=StateSnapshotRef.model_validate(views.bound_state_snapshot_ref.model_dump()),
        limits=limits,
    )
    assert reopened.layout is not None
    assert reopened.layout.schema_version == "2.0"
    assert tuple(slot.slot_id for slot in reopened.layout.slots) == slot_ids
    assert len(reopened.state.model_scalar_state.values) == 513
    with pytest.raises(
        SnapshotStateLayoutError,
        match="model_scalar_state_layout_resource_profile_mismatch",
    ):
        _read_slots(
            store,
            built.record,
            StateSnapshotRef.model_validate(views.bound_state_snapshot_ref.model_dump()),
            slot_ids,
        )
    assert (
        len(
            _read_slots(
                store,
                built.record,
                StateSnapshotRef.model_validate(views.bound_state_snapshot_ref.model_dump()),
                slot_ids,
                limits=limits,
            )
        )
        == 513
    )


def test_registered_global_scalar_candidate_refuses_missing_source_wrong_registry_and_scope(
    tmp_path: Path,
) -> None:
    """Reject absent provenance and any registration outside the scalar contract."""
    from polisyos.foundry.data_plane import build_input_bindings
    from polisyos.runtime.quality.world_model_record import (
        _load_model_scalar_state_initial_snapshot,
        _policy_slot_map,
        _validate_model_scalar_state_source,
    )

    store = FileSystemCAS(tmp_path / "cas")
    _write_fabric_world_snapshot(tmp_path)
    data_snapshot_ref = _data_snapshot_ref(store)
    selected_registry = _model_scalar_registry(store)
    other_registry = _model_scalar_registry(store, slot_id="finance.other_stock")
    substrate = _substrate_registry()
    substrate_ref = persist_substrate_registry(store, substrate)
    with pytest.raises(
        WorldModelRecordError,
        match="model_scalar_state_initial_snapshot_required",
    ):
        build_world_model_record(
            store,
            fabric_world_ref=_fabric_ref(tmp_path),
            data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
            data_snapshot_ref=data_snapshot_ref,
            model_spec=_model_spec(data_snapshot_ref, selected_registry.bundle_ref),
            skg_causal_prior_ref=_skg_ref(tmp_path),
            substrate_registry=substrate,
            substrate_registry_artifact_ref=substrate_ref,
            registry_bundle_artifact_ref=selected_registry.bundle_ref,
            region_or_jurisdiction="UA-30",
            population_scope="wartime_msme",
            policy_domain="fiscal_credit",
            valid_time_scope="2026-05-24/2026-12-31",
            tx_time_scope="2026-05-24T12:00:00+00:00",
            resolution="firm_month",
            branch_mode=BranchMode.OBSERVED,
            policy_slot_ids=(_MODEL_SCALAR_SLOT,),
            producer_ref="test.registered_model_scalar_candidate",
            model_scalar_state_slot_ids=(_MODEL_SCALAR_SLOT,),
            model_scalar_state_initial_snapshot_ref=data_snapshot_ref,
            candidate_only=True,
            limitations=WorldModelLimitations(
                admissibility_blockers=("controlled_candidate_scalar_source",)
            ),
        )

    source_ref = _model_scalar_source_ref(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=selected_registry.bundle_ref,
    )
    base_bindings = build_input_bindings(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=selected_registry.bundle_ref,
        rules=[],
        notes=[f"world_model_record_snapshot_id:{SNAPSHOT_ID}"],
        return_selected_profile=True,
    )
    absent_snapshot_ref = _model_scalar_initial_snapshot(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=selected_registry.bundle_ref,
        source_ref=source_ref,
        initial_value=None,
    )
    with pytest.raises(
        WorldModelRecordError,
        match="model_scalar_state_initial_slot_unknown",
    ):
        _load_model_scalar_state_initial_snapshot(
            store,
            snapshot_ref=absent_snapshot_ref,
            source_ref=source_ref,
            base_snapshot_ref=base_bindings.bound_state_snapshot_ref,
            registry_bundle_ref=selected_registry.bundle_ref,
            slot_ids=(_MODEL_SCALAR_SLOT,),
        )
    wrong_layout_snapshot_ref = _model_scalar_initial_snapshot(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=selected_registry.bundle_ref,
        source_ref=source_ref,
        initial_value=Decimal("1"),
    )
    with pytest.raises(
        WorldModelRecordError,
        match="model_scalar_state_initial_snapshot_layout_mismatch",
    ):
        _load_model_scalar_state_initial_snapshot(
            store,
            snapshot_ref=wrong_layout_snapshot_ref,
            source_ref=source_ref,
            base_snapshot_ref=base_bindings.bound_state_snapshot_ref,
            registry_bundle_ref=other_registry.bundle_ref,
            slot_ids=(_MODEL_SCALAR_SLOT,),
        )
    with pytest.raises(
        WorldModelRecordError,
        match="model_scalar_state_source_binding_mismatch",
    ):
        _validate_model_scalar_state_source(
            store,
            source_ref=source_ref,
            data_snapshot_ref=data_snapshot_ref,
            registry_bundle_ref=other_registry.bundle_ref,
        )

    wrong_scope = SlotSpec(
        slot_id=_MODEL_SCALAR_SLOT,
        scope=SlotScope.PER_AGENT,
        value_type=SlotValueType.DECIMAL,
        unit=UnitRef(unit_id="usd"),
        kind=SlotKind.STOCK,
        merge_rule=MergeRuleRef(rule_id="sum"),
        dtype="float32",
        shape=[],
    )
    with pytest.raises(
        WorldModelRecordError,
        match="world_model_scalar_state_slot_profile_unsupported",
    ):
        _policy_slot_map(
            SlotRegistry(slots={_MODEL_SCALAR_SLOT: wrong_scope}),
            policy_slot_ids=(_MODEL_SCALAR_SLOT,),
            model_scalar_state_slot_ids=(_MODEL_SCALAR_SLOT,),
        )


def test_data_snapshot_manifest_inputs_are_consumed_and_reject_removed_or_mutated_edges(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts import input_ref_from_artifact_ref, load_core_json_artifact
    from polisyos.runtime.quality.data_snapshot_lineage import (
        DataSnapshotLineageError,
        validate_data_snapshot_owner_lineage,
    )

    store = FileSystemCAS(tmp_path / "cas")
    snapshot_ref = _data_snapshot_ref(store, snapshot_id="fixture-snapshot-manifest-lineage")
    snapshot = DataSnapshot.model_validate(load_core_json_artifact(store, snapshot_ref))
    expected_input = input_ref_from_artifact_ref(snapshot.data_ref, role="data_ref")

    assert snapshot_ref.manifest_profile_sha256 is not None
    assert snapshot.data_ref.manifest_profile_sha256 is not None
    assert snapshot.stats["snapshot_id"] == "fixture-snapshot-manifest-lineage"
    assert load_core_json_artifact(store, snapshot.data_ref) == FABRIC_PAYLOAD
    assert store.get_manifest(snapshot_ref).inputs == [expected_input]
    validate_data_snapshot_owner_lineage(store, snapshot_ref, snapshot)

    malformed_inputs = (
        [],
        [input_ref_from_artifact_ref(snapshot.data_ref, role="quality_report_ref")],
    )
    for inputs in malformed_inputs:
        malformed_ref = store.put_json(
            snapshot,
            PutOptions(
                kind=DataSnapshot.ARTIFACT_KIND,
                media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                    version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
                ),
                inputs=list(inputs),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        with pytest.raises(
            DataSnapshotLineageError,
            match="data_snapshot_manifest_inputs_mismatch",
        ):
            validate_data_snapshot_owner_lineage(store, malformed_ref, snapshot)


def test_world_model_record_content_binds_same_snapshot_and_rejects_mismatch(
    tmp_path: Path,
) -> None:
    store, built, model_spec, _registry_bundle_ref = _build_record(tmp_path)
    repeat = build_world_model_record(
        store,
        fabric_world_ref=_fabric_ref(tmp_path),
        data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
        data_snapshot_ref=built.data_snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=_skg_ref(tmp_path),
        substrate_registry=_substrate_registry(),
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=("agents.income", "government.balance"),
        producer_ref="test.world_model_record_builder",
        required_substrate_families=("firm_fundamentals",),
    )

    assert repeat.record.content_hash == built.record.content_hash
    assert repeat.record.world_model_record_id == built.record.world_model_record_id

    changed_substrate = build_world_model_record(
        store,
        fabric_world_ref=_fabric_ref(tmp_path),
        data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
        data_snapshot_ref=built.data_snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=_skg_ref(tmp_path),
        substrate_registry=_substrate_registry(coverage_score=0.7),
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=("agents.income", "government.balance"),
        producer_ref="test.world_model_record_builder",
        required_substrate_families=("firm_fundamentals",),
    )

    assert changed_substrate.record.substrate_registry_ref.substrate_version_id != (
        built.record.substrate_registry_ref.substrate_version_id
    )
    assert changed_substrate.record.content_hash != built.record.content_hash

    _write_fabric_world_snapshot(tmp_path, snapshot_id="snapshot-other")
    with pytest.raises(WorldModelRecordError, match="world_substrate_version_mismatch"):
        build_world_model_record(
            store,
            fabric_world_ref=_fabric_ref(tmp_path, snapshot_id="snapshot-other"),
            data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
            data_snapshot_ref=built.data_snapshot_ref,
            model_spec=model_spec,
            skg_causal_prior_ref=_skg_ref(tmp_path),
            substrate_registry=_substrate_registry(),
            region_or_jurisdiction="UA-30",
            population_scope="wartime_msme",
            policy_domain="fiscal_credit",
            valid_time_scope="2026-05-24/2026-12-31",
            tx_time_scope="2026-05-24T12:00:00+00:00",
            resolution="firm_month",
            branch_mode=BranchMode.OBSERVED,
            policy_slot_ids=("agents.income",),
            producer_ref="test.world_model_record_builder",
            required_substrate_families=("firm_fundamentals",),
        )


def test_world_model_record_manifest_and_readback_bind_exact_registry_cas_input(
    tmp_path: Path,
) -> None:
    store, built, persisted_registry_ref = _build_record_with_substrate_registry_ref(tmp_path)

    assert isinstance(store, CoreJSONArtifactStore)
    read_back = load_world_model_record(store, built.record_ref)
    persisted_registry = load_substrate_registry(store, persisted_registry_ref)
    manifest = store.get_manifest(built.record_ref.artifact_id)
    registry_edges = [
        input_ref
        for input_ref in manifest.inputs
        if input_ref.role == "input.substrate_registry_ref"
    ]
    projection = read_back.substrate_registry_ref

    assert read_back == built.record
    assert projection.registry_artifact_ref == str(persisted_registry_ref.artifact_id)
    assert projection.substrate_version_id == persisted_registry.substrate_version_id
    assert projection.content_hash == persisted_registry.content_hash
    assert {
        (entry.source_id, entry.family_id, entry.entry_content_hash)
        for entry in projection.resolved_entries
    } == {
        (entry.source_id, entry.family_id, entry.entry_content_hash)
        for entry in persisted_registry.entries
    }
    assert len(registry_edges) == 1
    assert str(registry_edges[0].artifact_id) == str(persisted_registry_ref.artifact_id)
    selected_registry_view = world_model_artifact_views(read_back).substrate_registry_ref
    assert selected_registry_view is not None
    assert selected_registry_view.manifest_profile_sha256 is not None
    assert (
        selected_registry_view.manifest_profile_sha256
        == persisted_registry_ref.manifest_profile_sha256
    )
    assert (
        registry_edges[0].manifest_profile_sha256 == selected_registry_view.manifest_profile_sha256
    )


def test_world_model_record_build_and_readback_use_guarded_core_json_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """WMR admission and readback keep every selected CAS operation behind the guard."""
    store = FileSystemCAS(tmp_path / "guarded-world-model-cas")
    _write_fabric_world_snapshot(tmp_path)
    data_snapshot_ref = _data_snapshot_ref(store)
    registry_bundle = build_default_registry_bundle(store)
    model_spec = _model_spec(data_snapshot_ref, registry_bundle.bundle_ref)
    persisted_registry_ref = persist_substrate_registry(store, _substrate_registry())

    guard = BlockingDependencyGuard(
        dependency_name="test-guarded-world-model-cas",
        timeout_seconds=2.0,
        breaker=CircuitBreaker(
            "test-guarded-world-model-cas",
            CircuitBreakerConfig(min_throughput=1),
        ),
    )
    request.addfinalizer(guard.close)
    guard_calls: list[str] = []
    guarded_run = guard.run

    def record_guard_call(
        function: Callable[..., object], *args: object, **kwargs: object
    ) -> object:
        guard_calls.append(function.__name__)
        return guarded_run(function, *args, **kwargs)

    monkeypatch.setattr(guard, "run", record_guard_call)
    guarded_store = GuardedDependencyProxy(target=store, guard=guard)
    assert matches_artifact_store_protocol(guarded_store, CoreJSONArtifactStore)

    built = build_world_model_record(
        guarded_store,
        fabric_world_ref=_fabric_ref(tmp_path),
        data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
        data_snapshot_ref=data_snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=_skg_ref(tmp_path),
        substrate_registry=_substrate_registry(),
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=("agents.income", "government.balance"),
        producer_ref="test.world_model_record_builder",
        required_substrate_families=("firm_fundamentals",),
        substrate_registry_artifact_ref=persisted_registry_ref,
    )
    loaded = load_world_model_record(guarded_store, built.record_ref)

    assert loaded == built.record
    assert guarded_store._target is store
    assert "get_raw_manifest_bytes" in guard_calls
    assert "get_bytes" in guard_calls
    assert "put_json" in guard_calls or "put_bytes" in guard_calls


def test_wmr_builder_refuses_store_without_raw_manifest_reader_before_io(
    tmp_path: Path,
) -> None:
    """WMR semantic loading refuses before reading or writing through a weak store."""

    class StoreWithoutRawManifestReader:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def _unexpected(self, name: str) -> NoReturn:
            self.calls.append(name)
            raise AssertionError(f"unexpected ArtifactStore access: {name}")

        def has(self, *args: object, **kwargs: object) -> NoReturn:
            self._unexpected("has")

        def get_bytes(self, *args: object, **kwargs: object) -> NoReturn:
            self._unexpected("get_bytes")

        def get_manifest(self, *args: object, **kwargs: object) -> NoReturn:
            self._unexpected("get_manifest")

        def put_bytes(self, *args: object, **kwargs: object) -> NoReturn:
            self._unexpected("put_bytes")

        def put_json(self, *args: object, **kwargs: object) -> NoReturn:
            self._unexpected("put_json")

        def verify(self, *args: object, **kwargs: object) -> NoReturn:
            self._unexpected("verify")

        def iter_artifact_ids(self, *args: object, **kwargs: object) -> NoReturn:
            self._unexpected("iter_artifact_ids")

    backing_store = FileSystemCAS(tmp_path / "cas")
    data_snapshot_ref = _data_snapshot_ref(backing_store)
    registry_bundle = build_default_registry_bundle(backing_store)
    model_spec = _model_spec(data_snapshot_ref, registry_bundle.bundle_ref)
    weak_store = StoreWithoutRawManifestReader()

    assert isinstance(weak_store, ArtifactStore)
    assert not isinstance(weak_store, CoreJSONArtifactStore)
    with pytest.raises(
        WorldModelRecordError,
        match="world_model_store_core_json_reader_unsupported",
    ):
        build_world_model_record(
            weak_store,
            fabric_world_ref=_fabric_ref(tmp_path),
            data_forge_snapshot_binding_path=tmp_path / "unread-binding.json",
            data_snapshot_ref=data_snapshot_ref,
            model_spec=model_spec,
            skg_causal_prior_ref=_skg_ref(tmp_path),
            substrate_registry=_substrate_registry(),
            region_or_jurisdiction="UA-30",
            population_scope="wartime_msme",
            policy_domain="fiscal_credit",
            valid_time_scope="2026-05-24/2026-12-31",
            tx_time_scope="2026-05-24T12:00:00+00:00",
            resolution="firm_month",
            branch_mode=BranchMode.OBSERVED,
            policy_slot_ids=("agents.income",),
            producer_ref="test.world_model_record_builder",
        )

    assert weak_store.calls == []


def test_wmr_loader_rejects_sibling_substrate_registry_manifest_view(
    tmp_path: Path,
) -> None:
    """A valid sibling CAS manifest cannot replace the WMR-selected registry view."""
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.pdc import WorldModelArtifactViews

    store, built, selected_registry_ref = _build_record_with_substrate_registry_ref(tmp_path)
    loaded = load_world_model_record(store, built.record_ref)
    base_views = world_model_artifact_views(loaded)
    selected_registry_view = base_views.substrate_registry_ref
    assert selected_registry_view is not None
    assert selected_registry_view.manifest_profile_sha256 is not None

    manifest = store.get_manifest(selected_registry_ref)
    assert manifest.canon is not None
    sibling_ref = store.put_bytes(
        store.get_bytes(selected_registry_ref),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            inputs=manifest.inputs,
            canon=manifest.canon,
            warnings=[
                WarningRecord(
                    code="fixture.sibling_substrate_registry_view",
                    msg="Same registry bytes, a different selected manifest profile.",
                )
            ],
        ),
        return_selected_profile=True,
    )
    assert sibling_ref.artifact_id == selected_registry_ref.artifact_id
    assert sibling_ref.manifest_profile_sha256 is not None
    assert sibling_ref.manifest_profile_sha256 != selected_registry_view.manifest_profile_sha256
    assert load_substrate_registry(store, sibling_ref) == load_substrate_registry(
        store, selected_registry_view
    )

    sibling_view = ArtifactRef.model_validate(sibling_ref.model_dump(mode="python"))
    changed_views = WorldModelArtifactViews.model_validate(
        {
            **base_views.model_dump(mode="python"),
            "substrate_registry_ref": sibling_view,
        }
    )
    draft = loaded.model_copy(
        update={
            "artifact_views": changed_views,
            "world_model_record_id": "world_model_record_0000000000000000",
            "content_hash": "sha256:" + "0" * 64,
        }
    )
    forged_hash = world_model_record_content_hash(draft)
    forged = WorldModelRecord.model_validate(
        {
            **loaded.model_dump(mode="json"),
            "artifact_views": changed_views.model_dump(mode="json"),
            "world_model_record_id": (
                f"world_model_record_{forged_hash.removeprefix('sha256:')[:16]}"
            ),
            "content_hash": forged_hash,
        }
    )
    original_manifest = store.get_manifest(built.record_ref)
    forged_ref = persist_world_model_record(
        store,
        forged,
        inputs=original_manifest.inputs,
    )

    with pytest.raises(WorldModelRecordError, match=r"lineage|integrity"):
        load_world_model_record(store, forged_ref)


def test_wmr_default_persistence_records_derived_lineage(tmp_path: Path) -> None:
    """Default WMR persistence keeps the selected input views loadable."""
    store, built, _model_spec, _registry_ref = _build_record(tmp_path)

    persisted_ref = persist_world_model_record(store, built.record)

    assert load_world_model_record(store, persisted_ref) == built.record
    explicitly_empty_ref = persist_world_model_record(store, built.record, inputs=())
    with pytest.raises(WorldModelRecordError, match="world model manifest lineage mismatch"):
        load_world_model_record(store, explicitly_empty_ref)


def test_wmr_fresh_intake_rechecks_fabric_bridge_snapshot_owner_edges(tmp_path: Path) -> None:
    """A selected WMR cannot turn a broken legacy owner edge into a fresh intake."""
    from datetime import UTC, datetime

    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
    from polisyos.core.contracts.fabric import DataSnapshot, DataViewRequestRef
    from polisyos.ir.connectors import DataVersion, FetchResult, QualityTier, VersionStrategy
    from polisyos.ir.model_layer.queries import DataViewRequest as QueryDataViewRequest
    from polisyos.scientist.adapters.fabric_bridge import DefaultFabricPort

    now = datetime(2026, 5, 24, tzinfo=UTC)

    def build_owner_snapshot(store: FileSystemCAS):
        request = QueryDataViewRequest(
            schema_version="1.0",
            request_id="wmr_owner_snapshot_request",
            view_type="table",
            metrics=["social_trust"],
        )
        request_ref = store.put_json(
            request,
            ArtifactWriteOptions(
                kind="ir.data_view_request",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.ir.DataViewRequest", version="1.0"),
            ),
            return_selected_profile=True,
        )

        def fetch_data(**_kwargs: object) -> FetchResult[object]:
            return FetchResult(
                data=[{"country_code": "UA", "value": 0.61}],
                row_count=1,
                schema_id="social_trust",
                schema_version="1.0",
                version=DataVersion(
                    strategy=VersionStrategy.TIMESTAMP,
                    value=now.isoformat(),
                    timestamp=now,
                ),
                fetched_at=now,
                source_updated_at=now,
                completeness=1.0,
                quality_tier=QualityTier.GOLD,
                quality_flags=frozenset(),
                bytes_transferred=128,
            )

        produced_ref = DefaultFabricPort(fetch_data=fetch_data).snapshot(
            store,
            DataViewRequestRef.model_validate(request_ref.model_dump(mode="python")),
        )
        produced = DataSnapshot.model_validate(load_core_json_artifact(store, produced_ref))
        snapshot = produced.model_copy(
            update={"stats": {**produced.stats, "snapshot_id": SNAPSHOT_ID}}
        )
        produced_manifest = store.get_manifest(produced_ref)
        assert produced_manifest.artifact_schema is not None
        return store.put_json(
            snapshot,
            ArtifactWriteOptions(
                kind=DataSnapshot.ARTIFACT_KIND,
                media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                schema=produced_manifest.artifact_schema,
                inputs=list(produced_manifest.inputs),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )

    store, built, _model_spec, _registry_ref = _build_record(
        tmp_path,
        data_snapshot_factory=build_owner_snapshot,
    )
    assert load_world_model_record(store, built.record_ref) == built.record

    assert built.record.artifact_views is not None
    valid_snapshot_ref = built.record.artifact_views.data_snapshot_ref
    valid_manifest = store.get_manifest(valid_snapshot_ref)
    assert valid_manifest.artifact_schema is not None
    valid_snapshot = DataSnapshot.model_validate(load_core_json_artifact(store, valid_snapshot_ref))
    bad_snapshot_ref = store.put_json(
        valid_snapshot,
        ArtifactWriteOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=valid_manifest.artifact_schema,
            inputs=[edge for edge in valid_manifest.inputs if edge.role != "data_view_request_ref"],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    changed_views = built.record.artifact_views.model_copy(
        update={"data_snapshot_ref": bad_snapshot_ref}
    )
    draft = built.record.model_copy(
        update={
            "artifact_views": changed_views,
            "world_model_record_id": "world_model_record_0000000000000000",
            "content_hash": "sha256:" + "0" * 64,
        }
    )
    content_hash = world_model_record_content_hash(draft)
    forged = WorldModelRecord.model_validate(
        {
            **built.record.model_dump(mode="json"),
            "artifact_views": changed_views.model_dump(mode="json"),
            "world_model_record_id": f"world_model_record_{content_hash.removeprefix('sha256:')[:16]}",
            "content_hash": content_hash,
        }
    )
    forged_ref = persist_world_model_record(store, forged)
    with pytest.raises(WorldModelRecordError, match="data_snapshot_owner"):
        load_world_model_record(store, forged_ref)


def test_world_model_record_rejects_non_cas_registry_ref(tmp_path: Path) -> None:
    with pytest.raises(WorldModelRecordError, match="substrate_registry_artifact_ref_invalid"):
        _build_record_with_substrate_registry_ref(
            tmp_path,
            supplied_ref="repo://substrate-registry/not-a-cas-artifact",
        )


def test_world_model_record_rejects_mismatched_registry_content_ref(tmp_path: Path) -> None:
    with pytest.raises(
        WorldModelRecordError,
        match="substrate_registry_artifact_ref_content_mismatch",
    ):
        _build_record_with_substrate_registry_ref(
            tmp_path,
            bound_registry=_substrate_registry(),
            persisted_registry=_substrate_registry(coverage_score=0.7),
        )


def test_world_model_record_rejects_unregistered_required_substrate(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    _write_fabric_world_snapshot(tmp_path)
    data_snapshot_ref = _data_snapshot_ref(store)
    registry_bundle = build_default_registry_bundle(store)
    model_spec = _model_spec(data_snapshot_ref, registry_bundle.bundle_ref)

    with pytest.raises(WorldModelRecordError, match="substrate_entry_unresolved"):
        build_world_model_record(
            store,
            fabric_world_ref=_fabric_ref(tmp_path),
            data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
            data_snapshot_ref=data_snapshot_ref,
            model_spec=model_spec,
            skg_causal_prior_ref=_skg_ref(tmp_path),
            substrate_registry=_substrate_registry(),
            region_or_jurisdiction="UA-30",
            population_scope="wartime_msme",
            policy_domain="fiscal_credit",
            valid_time_scope="2026-05-24/2026-12-31",
            tx_time_scope="2026-05-24T12:00:00+00:00",
            resolution="firm_month",
            branch_mode=BranchMode.OBSERVED,
            policy_slot_ids=("agents.income",),
            producer_ref="test.world_model_record_builder",
            required_substrate_families=("unregistered_future_family",),
        )


def test_world_model_record_consumes_free_grow_registered_substrate(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    _write_fabric_world_snapshot(tmp_path)
    data_snapshot_ref = _data_snapshot_ref(store)
    registry_bundle = build_default_registry_bundle(store)
    model_spec = _model_spec(data_snapshot_ref, registry_bundle.bundle_ref)
    base_registry = _substrate_registry()
    updated_registry = register_substrate_entry(
        base_registry,
        _future_substrate_registration(),
    )

    built = build_world_model_record(
        store,
        fabric_world_ref=_fabric_ref(tmp_path),
        data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
        data_snapshot_ref=data_snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=_skg_ref(tmp_path),
        substrate_registry=updated_registry,
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=("agents.income",),
        producer_ref="test.world_model_record_builder",
        required_substrate_families=("future_observation_family",),
    )

    assert built.record.substrate_registry_ref.substrate_version_id == (
        updated_registry.substrate_version_id
    )
    assert built.record.substrate_registry_ref.resolved_entries[0].source_id == (
        "acquisition:test_future_source"
    )
    assert built.record.substrate_registry_ref.resolved_entries[0].trust_tier == ("weak_anchor")


def test_world_model_record_rejects_unresolved_fabric_world_snapshot(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    data_snapshot_ref = _data_snapshot_ref(store)
    registry_bundle = build_default_registry_bundle(store)
    model_spec = _model_spec(data_snapshot_ref, registry_bundle.bundle_ref)

    with pytest.raises(WorldModelRecordError, match="fabric_world_snapshot_unresolved"):
        build_world_model_record(
            store,
            fabric_world_ref=_fabric_ref(tmp_path),
            data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
            data_snapshot_ref=data_snapshot_ref,
            model_spec=model_spec,
            skg_causal_prior_ref=_skg_ref(tmp_path),
            substrate_registry=_substrate_registry(),
            region_or_jurisdiction="UA-30",
            population_scope="wartime_msme",
            policy_domain="fiscal_credit",
            valid_time_scope="2026-05-24/2026-12-31",
            tx_time_scope="2026-05-24T12:00:00+00:00",
            resolution="firm_month",
            branch_mode=BranchMode.OBSERVED,
            policy_slot_ids=("agents.income",),
            producer_ref="test.world_model_record_builder",
            required_substrate_families=("firm_fundamentals",),
        )


def test_world_model_record_rejects_empty_fabric_world_snapshot(tmp_path: Path) -> None:
    with pytest.raises(WorldModelRecordError, match="fabric_world_empty"):
        _build_record_with_fabric_node(tmp_path, node_id=None)


def test_world_model_record_rejects_empty_fabric_branch_as_of_view(
    tmp_path: Path,
) -> None:
    with pytest.raises(WorldModelRecordError, match=r"fabric_world_(branch|as_of)_empty"):
        _build_record_with_fabric_node(
            tmp_path,
            node_id="world.audit.fixture",
            include_as_of_facts=False,
        )


def test_world_model_record_rejects_fabric_as_of_view_with_no_visible_rows(
    tmp_path: Path,
) -> None:
    with pytest.raises(WorldModelRecordError, match=r"fabric_world_(branch|as_of)_empty"):
        _build_record_with_fabric_node(
            tmp_path,
            node_id="world.audit.fixture",
            fact_tx_time="2026-05-25T12:00:00Z",
        )


def test_world_model_record_binds_when_all_fabric_query_modes_are_populated(
    tmp_path: Path,
) -> None:
    built = _build_record_with_fabric_node(tmp_path, node_id="world.audit.fixture")

    assert built.record.fabric_world_ref.content_query_digest is not None
    assert built.record.fabric_world_ref.content_query_row_count == 1


def test_world_model_record_hash_binds_fabric_query_content(tmp_path: Path) -> None:
    same_a = _build_record_with_fabric_node(
        tmp_path / "same-a",
        node_id="world.audit.fixture",
    )
    same_b = _build_record_with_fabric_node(
        tmp_path / "same-b",
        node_id="world.audit.fixture",
    )
    different = _build_record_with_fabric_node(
        tmp_path / "different",
        node_id="world.audit.different_fixture",
    )

    assert same_a.record.fabric_world_ref.snapshot_root != (
        same_b.record.fabric_world_ref.snapshot_root
    )
    assert same_a.record.content_hash == same_b.record.content_hash
    assert same_a.record.world_model_record_id == same_b.record.world_model_record_id
    assert same_a.record.content_hash != different.record.content_hash
    assert same_a.record.fabric_world_ref.content_query_digest != (
        different.record.fabric_world_ref.content_query_digest
    )
    assert same_a.record.fabric_world_ref.content_query_row_count == 1
    assert different.record.fabric_world_ref.content_query_row_count == 1


def test_world_model_record_rejects_unresolved_skg_prior_ref(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    _write_fabric_world_snapshot(tmp_path)
    data_snapshot_ref = _data_snapshot_ref(store)
    registry_bundle = build_default_registry_bundle(store)
    model_spec = _model_spec(data_snapshot_ref, registry_bundle.bundle_ref)
    bogus_skg_ref = SkgCausalPriorRef(
        skg_snapshot_ref="duckdb://not-the-built-skg#v999999",
        skg_version_id="999999",
        source_data_snapshot_id=SNAPSHOT_ID,
        edge_prior_refs=("skg-edge://bogus",),
        transport_score_refs=("skg-transport://bogus",),
        query_trace_refs=("g2-skg-query-trace:bogus",),
    )

    with pytest.raises(WorldModelRecordError, match="skg_prior_ref_unresolved"):
        build_world_model_record(
            store,
            fabric_world_ref=_fabric_ref(tmp_path),
            data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
            data_snapshot_ref=data_snapshot_ref,
            model_spec=model_spec,
            skg_causal_prior_ref=bogus_skg_ref,
            substrate_registry=_substrate_registry(),
            region_or_jurisdiction="UA-30",
            population_scope="wartime_msme",
            policy_domain="fiscal_credit",
            valid_time_scope="2026-05-24/2026-12-31",
            tx_time_scope="2026-05-24T12:00:00+00:00",
            resolution="firm_month",
            branch_mode=BranchMode.OBSERVED,
            policy_slot_ids=("agents.income",),
            producer_ref="test.world_model_record_builder",
            required_substrate_families=("firm_fundamentals",),
        )


def test_world_model_record_hash_is_location_invariant_for_local_skg_ref(
    tmp_path: Path,
) -> None:
    _store_a, built_a, _model_spec_a, _registry_a = _build_record(tmp_path / "root-a")
    _store_b, built_b, _model_spec_b, _registry_b = _build_record(tmp_path / "root-b")

    assert built_a.record.skg_causal_prior_ref.skg_snapshot_ref != (
        built_b.record.skg_causal_prior_ref.skg_snapshot_ref
    )
    assert built_a.record.content_hash == built_b.record.content_hash
    assert built_a.record.world_model_record_id == built_b.record.world_model_record_id


def test_world_model_record_resolves_n2_atom_ref_and_binds_target_slots(
    tmp_path: Path,
) -> None:
    _store, built, _built_model_spec, _registry_bundle_ref = _build_record(tmp_path)
    atom = _atom_for_record(built.record)

    resolved = resolve_intervention_atom_world_binding(atom, built.record)

    assert resolved.world_model_record_id == built.record.world_model_record_id
    assert resolved.world_model_record_content_hash == built.record.content_hash
    assert {slot.slot_id: slot.state_path for slot in resolved.target_slot_bindings} == {
        "agents.income": "agents.income",
        "government.balance": "government_balance",
    }

    one_slot_store = FileSystemCAS(tmp_path / "one-slot-cas")
    one_slot_data_snapshot_ref = _data_snapshot_ref(one_slot_store)
    one_slot_registry_bundle = build_default_registry_bundle(one_slot_store)

    def build_one_slot(slot_id: str):
        return build_world_model_record(
            one_slot_store,
            fabric_world_ref=_fabric_ref(tmp_path),
            data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
            data_snapshot_ref=one_slot_data_snapshot_ref,
            model_spec=_model_spec(one_slot_data_snapshot_ref, one_slot_registry_bundle.bundle_ref),
            skg_causal_prior_ref=_skg_ref(tmp_path),
            substrate_registry=_substrate_registry(),
            region_or_jurisdiction="UA-30",
            population_scope="wartime_msme",
            policy_domain="fiscal_credit",
            valid_time_scope="2026-05-24/2026-12-31",
            tx_time_scope="2026-05-24T12:00:00+00:00",
            resolution="firm_month",
            branch_mode=BranchMode.OBSERVED,
            policy_slot_ids=(slot_id,),
            producer_ref="test.world_model_record_builder",
            required_substrate_families=("firm_fundamentals",),
        )

    with pytest.raises(WorldModelRecordError, match="world_slot_state_path_missing") as absent:
        build_one_slot("test.unregistered_position")
    assert absent.value.code == "world_slot_state_path_missing"

    one_slot = build_one_slot("agents.income")
    broken_atom = _atom_for_record(one_slot.record)
    with pytest.raises(
        WorldModelRecordError, match=r"slot 'government\.balance' has no binding"
    ) as omitted:
        resolve_intervention_atom_world_binding(broken_atom, one_slot.record)
    assert omitted.value.code == "world_slot_binding_missing"


def test_world_model_record_missing_required_binding_fails_closed(tmp_path: Path) -> None:
    _store, built, _model_spec, _registry_bundle_ref = _build_record(tmp_path)
    payload = built.record.model_dump(mode="json")
    payload.pop("fabric_world_ref")

    with pytest.raises(ValueError):
        WorldModelRecord.model_validate(payload)


def test_world_model_record_source_does_not_create_parallel_world_store() -> None:
    module_path = (
        Path(__file__).resolve().parents[4]
        / "src"
        / "polisyos"
        / "runtime"
        / "quality"
        / "world_model_record.py"
    )
    source = module_path.read_text(encoding="utf-8")
    src_root = Path(__file__).resolve().parents[4] / "src" / "polisyos"

    assert "SyntheticWorld" not in source
    assert "class WorldStore" not in source
    assert "class WorldStateEngine" not in source
    assert not list(src_root.rglob("gy_n3_*.py"))


@pytest.mark.parametrize(
    "selected_boundary",
    ["data_snapshot", "bound_state_snapshot"],
)
def test_wmr_v2_persists_selected_views_before_record_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selected_boundary: str,
) -> None:
    """Selected input views survive through the versioned WMR owner."""
    import polisyos.runtime.quality.world_model_record as world_model_module

    store = FileSystemCAS(tmp_path / "cas")
    _write_fabric_world_snapshot(tmp_path)
    selected_payload_ref = store.put_json(
        FABRIC_PAYLOAD,
        PutOptions(kind="fabric.world_payload", media_type="application/json"),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert selected_payload_ref.manifest_profile_sha256 is not None
    data_snapshot = DataSnapshot(
        data_ref=selected_payload_ref,
        stats={"snapshot_id": SNAPSHOT_ID},
        notes=[f"snapshot_id:{SNAPSHOT_ID}"],
    )
    default_data_snapshot_ref = store.put_json(
        data_snapshot,
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[
                InputRef(
                    artifact_id=selected_payload_ref.artifact_id,
                    role="data_ref",
                    manifest_profile_sha256=selected_payload_ref.manifest_profile_sha256,
                )
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    registry_bundle = build_default_registry_bundle(store)
    manifest = store.get_manifest(default_data_snapshot_ref)
    assert manifest.canon is not None
    selected_data_snapshot_ref = store.put_bytes(
        store.get_bytes(default_data_snapshot_ref),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            inputs=manifest.inputs,
            canon=manifest.canon,
            warnings=[
                WarningRecord(
                    code="fixture.selected_data_snapshot_view",
                    msg="This input has a selected manifest profile.",
                )
            ],
        ),
        return_selected_profile=True,
    )
    assert selected_data_snapshot_ref.manifest_profile_sha256 is not None

    selected_ref = selected_data_snapshot_ref
    data_snapshot_ref = default_data_snapshot_ref
    selected_role = "input.data_snapshot_ref"
    if selected_boundary == "data_snapshot":
        data_snapshot_ref = selected_data_snapshot_ref
    else:
        import polisyos.foundry.data_plane.bindings as bindings_module

        original_put_state_snapshot = bindings_module.put_state_snapshot
        selected_wrapper_refs = []

        def _put_selected_wrapper(*args, **kwargs):
            default_wrapper_ref = original_put_state_snapshot(*args, **kwargs)
            wrapper_bytes = store.get_bytes(default_wrapper_ref)
            wrapper_manifest = store.get_manifest(default_wrapper_ref)
            assert wrapper_manifest.canon is not None
            selected_wrapper_ref = store.put_bytes(
                wrapper_bytes,
                PutOptions(
                    kind=wrapper_manifest.kind,
                    media_type=wrapper_manifest.media_type,
                    schema=wrapper_manifest.artifact_schema,
                    inputs=wrapper_manifest.inputs,
                    canon=wrapper_manifest.canon,
                    warnings=[
                        WarningRecord(
                            code="fixture.selected_snapshot_wrapper_view",
                            msg="The wrapper has a selected manifest profile.",
                        )
                    ],
                ),
                return_selected_profile=True,
            )
            selected_wrapper_refs.append(selected_wrapper_ref)
            return selected_wrapper_ref

        monkeypatch.setattr(
            bindings_module,
            "put_state_snapshot",
            _put_selected_wrapper,
        )
        selected_role = "artifact.bound_state_snapshot_ref"

    model_spec = _model_spec(default_data_snapshot_ref, registry_bundle.bundle_ref)
    writes: list[tuple[str, object, object]] = []
    original_put_json = store.put_json

    def _record_writes(payload, options, *args, **kwargs):
        ref = original_put_json(payload, options, *args, **kwargs)
        writes.append((options.kind, payload, ref))
        return ref

    monkeypatch.setattr(store, "put_json", _record_writes)

    built = build_world_model_record(
        store,
        fabric_world_ref=_fabric_ref(tmp_path),
        data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
        data_snapshot_ref=data_snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=_skg_ref(tmp_path),
        substrate_registry=_substrate_registry(),
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=("agents.income", "government.balance"),
        producer_ref="test.world_model_record_builder",
        required_substrate_families=("firm_fundamentals",),
    )

    assert built.record.schema_version == "policyos.runtime.world_model_record.v2"
    assert built.record.artifact_views is not None
    if selected_boundary == "data_snapshot":
        actual_selected_ref = built.record.artifact_views.data_snapshot_ref
    else:
        actual_selected_ref = built.record.artifact_views.bound_state_snapshot_ref
        selected_ref = actual_selected_ref
    assert actual_selected_ref.manifest_profile_sha256 == (selected_ref.manifest_profile_sha256)
    assert load_world_model_record(store, built.record_ref) == built.record
    binding_writes = [item for item in writes if item[0] == "foundry.input_bindings"]
    assert len(binding_writes) == 1
    binding_ref = binding_writes[0][2]
    bindings = binding_writes[0][1]
    if selected_boundary == "data_snapshot":
        actual_selected_ref = bindings.data_snapshot_ref
        assert actual_selected_ref.manifest_profile_sha256 == (selected_ref.manifest_profile_sha256)
    else:
        actual_selected_ref = bindings.bound_state_snapshot_ref
        assert actual_selected_ref.manifest_profile_sha256 is not None
        selected_ref = actual_selected_ref
    assert any(item[0] == "foundry.input_binding_report" for item in writes)
    assert any(item[0] == world_model_module.WORLD_MODEL_RECORD_ARTIFACT_KIND for item in writes)
    binding_inputs = store.get_manifest(binding_ref).inputs
    assert any(
        item.role == selected_role
        and item.manifest_profile_sha256 == selected_ref.manifest_profile_sha256
        for item in binding_inputs
    )


def test_wmr_loader_rejects_sibling_n5_views_when_markers_are_rehashed(
    tmp_path: Path,
) -> None:
    """A valid sibling CAS view cannot replace the exact persisted WMR input."""

    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.pdc import WorldModelArtifactViews

    store, _base, model_spec, _registry_ref = _build_record(tmp_path)
    graph_payload = {"graph": "same content"}
    graph_default = store.put_json(
        graph_payload,
        PutOptions(kind="foundry.program_graph", media_type="application/json"),
    )
    graph_manifest = store.get_manifest(graph_default)
    graph_sibling = store.put_bytes(
        store.get_bytes(graph_default),
        PutOptions(
            kind=graph_manifest.kind,
            media_type=graph_manifest.media_type,
            schema=graph_manifest.artifact_schema,
            inputs=graph_manifest.inputs,
            warnings=[
                WarningRecord(
                    code="fixture.second_program_graph_view",
                    msg="Same graph bytes, independently typed manifest view.",
                )
            ],
        ),
    )
    ncm_payload = {"model": "same content"}
    ncm_default = store.put_json(
        ncm_payload,
        PutOptions(kind="ir.ncm_spec", media_type="application/json"),
    )
    ncm_manifest = store.get_manifest(ncm_default)
    ncm_sibling = store.put_bytes(
        store.get_bytes(ncm_default),
        PutOptions(
            kind=ncm_manifest.kind,
            media_type=ncm_manifest.media_type,
            schema=ncm_manifest.artifact_schema,
            inputs=ncm_manifest.inputs,
            warnings=[
                WarningRecord(
                    code="fixture.second_ncm_view",
                    msg="Same NCM bytes, independently typed manifest view.",
                )
            ],
        ),
    )
    assert graph_default.artifact_id == graph_sibling.artifact_id
    assert ncm_default.artifact_id == ncm_sibling.artifact_id
    assert graph_sibling.manifest_profile_sha256 is not None
    assert ncm_sibling.manifest_profile_sha256 is not None

    built = build_world_model_record(
        store,
        fabric_world_ref=_fabric_ref(tmp_path),
        data_forge_snapshot_binding_path=_write_data_forge_binding(tmp_path),
        data_snapshot_ref=_data_snapshot_ref(store),
        model_spec=model_spec,
        skg_causal_prior_ref=_skg_ref(tmp_path),
        substrate_registry=_substrate_registry(),
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=("agents.income", "government.balance"),
        producer_ref="test.world_model_record_builder",
        required_substrate_families=("firm_fundamentals",),
        program_graph_refs=(str(graph_default.artifact_id),),
        program_graph_view_refs=(graph_default,),
        ncm_refs=(str(ncm_default.artifact_id),),
        ncm_view_refs=(ncm_default,),
    )
    assert built.record.artifact_views is not None
    assert built.record.artifact_views.program_graph_refs == (graph_default,)
    assert built.record.artifact_views.ncm_refs == (ncm_default,)
    assert load_world_model_record(store, built.record_ref) == built.record

    sibling_graph_ref = ArtifactRef.model_validate(graph_sibling.model_dump(mode="python"))
    sibling_ncm_ref = ArtifactRef.model_validate(ncm_sibling.model_dump(mode="python"))
    changed_views = WorldModelArtifactViews.model_validate(
        {
            **built.record.artifact_views.model_dump(mode="python"),
            "program_graph_refs": (sibling_graph_ref,),
            "ncm_refs": (sibling_ncm_ref,),
        }
    )
    draft = built.record.model_copy(
        update={
            "artifact_views": changed_views,
            "world_model_record_id": "world_model_record_0000000000000000",
            "content_hash": "sha256:" + "0" * 64,
        }
    )
    forged_hash = world_model_record_content_hash(draft)
    forged = WorldModelRecord.model_validate(
        {
            **built.record.model_dump(mode="json"),
            "artifact_views": changed_views.model_dump(mode="json"),
            "world_model_record_id": (
                f"world_model_record_{forged_hash.removeprefix('sha256:')[:16]}"
            ),
            "content_hash": forged_hash,
        }
    )
    original_manifest = store.get_manifest(built.record_ref)
    forged_ref = persist_world_model_record(
        store,
        forged,
        inputs=original_manifest.inputs,
    )

    with pytest.raises(WorldModelRecordError, match=r"lineage|integrity"):
        load_world_model_record(store, forged_ref)
