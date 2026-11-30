"""Real selected compiler/registry fixture for candidate method-carried inputs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from polisyos.core.artifacts import ensure_ir_artifact_store, validate_core_model_json_artifact
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.execution_plan import ExecutionPlan, ExecutionPlanRef, MethodDagNode
from polisyos.core.contracts.fabric import DataSnapshot
from polisyos.core.contracts.foundry import CompileRequest, FoundryInputBindingRule
from polisyos.core.contracts.model_input_period_steps import ModelInputPeriodStepProfile
from polisyos.core.contracts.model_input_requirements import (
    ModelInputPhysicalEncoding,
    ModelInputPort,
    ModelInputPortDeclaration,
    load_model_input_port_declaration,
    persist_model_input_port_declaration,
)
from polisyos.core.contracts.variable_binding import (
    MeasurementAxis,
    MeasurementBindingProfile,
    MeasurementBindingProfileRef,
    ModelInputScope,
    VariableSemanticDefinition,
    VariableSemanticDefinitionRef,
)
from polisyos.core.registry import build_registry_bundle
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.data_plane.bindings import (
    build_input_bindings,
    reconcile_explicit_initial_binding_slots,
)
from polisyos.foundry.methods.registry import MethodRegistry
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.kernel import (
    DEFAULT_CONSTRAINT_REGISTRY,
    DEFAULT_MECHANISM_REGISTRY,
    DEFAULT_MERGE_RULE_REGISTRY,
    DEFAULT_METRIC_REGISTRY,
    DEFAULT_SELECTOR_FIELD_REGISTRY,
    DEFAULT_SLOT_REGISTRY,
    DEFAULT_UNITS_REGISTRY,
)
from polisyos.ir.kernel.slots import SlotKind, SlotRegistry
from polisyos.ir.kernel.time_semantics import TimeFrequency, TimeSemantics
from polisyos.ir.kernel.units import MoneyUnit
from polisyos.ir.model_layer.model_spec import ModelInputPortDeclarationRef, ModelSpec
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    TargetPopulationSpec,
    persist_policy_candidate_schema,
)
from tests._helpers.artifacts import (
    make_variable_representation as _representation,
)
from tests._helpers.artifacts import (
    make_variable_semantic_definition as _definition,
)
from tests._helpers.artifacts import (
    put_selected_variable_contract as _put_contract,
)
from tests._helpers.program_graph_tax_subsidy_input import ProgramGraphTaxSubsidyInputCase

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.core.artifacts import CoreJSONArtifactStore


def selected_method_tax_subsidy_policy() -> PolicySpec:
    """Return a real synthetic intervention for mixed mechanism/method tests."""
    from polisyos.ir.governance.policy_spec import InterventionSpec, MechanismBinding
    from polisyos.ir.governance.schedule import ScheduleSpec
    from polisyos.ir.governance.selector_expr import SelectorPredicate
    from polisyos.ir.model_layer.types import SelectorOperator

    return PolicySpec(
        policy_id="selected_method_input",
        interventions=[
            InterventionSpec(
                intervention_id="fixture_subsidy",
                kind="tax_subsidy",
                target=SelectorPredicate(field="id", operator=SelectorOperator.EQUALS, value="all"),
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={"rate": Decimal("0.125")},
            )
        ],
        mechanism_bindings=[
            MechanismBinding(
                binding_id="fixture_subsidy_binding",
                mechanism_id="tax_subsidy",
                intervention_ids=["fixture_subsidy"],
            )
        ],
    )


def prepare_selected_method_input_case(
    tmp_path: Path,
    *,
    method_class: type[Any],
    state_writes: tuple[str, ...] = ("government.balance",),
    declared: bool = True,
    shape: tuple[int, ...] = (),
    time_semantics: TimeSemantics | Literal["default"] | None = "default",
    scope: ModelInputScope | None = None,
    money_unit: MoneyUnit | None = None,
    method_input_slot: str = "period_flow",
    method_input_slots: tuple[str, ...] | None = None,
    method_instances: int = 1,
    mapped: bool = False,
    period_step_profile: bool = False,
    snapshot_id: str | None = None,
    policy_spec: PolicySpec | None = None,
    income_values: tuple[int, ...] = (0,),
    persistent_stock_slot: str | None = None,
    persistent_stock_value: float | None = 10_000_000_000.0,
    store: FileSystemCAS | None = None,
    opening_balance_usd: int | None = 10_000_000_000,
    explicit_initial_slot_values: Mapping[str, Any] | None = None,
    model_input_port_declaration_builder: Callable[[CoreJSONArtifactStore], ArtifactRef]
    | None = None,
    model_input_definition_refs: Mapping[str, VariableSemanticDefinitionRef] | None = None,
) -> tuple[ProgramGraphTaxSubsidyInputCase, dict[str, Any]]:
    """Compile real method instances and explicit scalar period-flow ports.

    Values and definitions are synthetic, candidate-only test inputs. The
    target stock means accumulated period flows since this model's origin;
    the fixture makes no cash-on-hand or empirical fiscal assertion.
    ``method_input_slots`` opts into distinct mapped sources and returns each
    explicit semantic port under ``metadata['method_inputs_by_slot']``.
    ``persistent_stock_slot`` selects a real original Snapshot 2.4 prestate;
    callers must also explicitly include that target in ``state_writes``.
    A caller-supplied store retains its lifetime. ``opening_balance_usd=None``
    omits both the original stock source and its binding; it is not a zero
    placeholder. An optional real declaration builder adds ports before the
    original model and graph are compiled.

    ``money_unit`` explicitly sets the selected model's USD valuation basis
    and the port representation before compilation. The omitted default keeps
    the existing registry and 2024-current representation bytes unchanged.
    ``model_input_definition_refs`` supplies the exact selected meaning for
    each declared input slot before its representation, model and graph are
    compiled. The omitted path retains the existing synthetic definitions.
    ``explicit_initial_slot_values`` adds literal registered physical-slot
    values and required source rules before the original snapshot is compiled.
    Exact canonical replay rejects coercion, rounding and implicit broadcasting;
    these synthetic values do not establish empirical source authority.
    """
    if opening_balance_usd is not None and type(opening_balance_usd) is not int:
        raise ValueError("selected_method_fixture_opening_stock_invalid")
    if money_unit is not None and type(money_unit) is not MoneyUnit:
        raise ValueError("selected_method_fixture_money_unit_invalid")
    if persistent_stock_slot is not None and opening_balance_usd != 10_000_000_000:
        raise ValueError("selected_method_fixture_prestate_profile_unsupported")
    if explicit_initial_slot_values is not None and not isinstance(
        explicit_initial_slot_values, Mapping
    ):
        raise ValueError("selected_method_fixture_explicit_initial_values_invalid")
    explicit_values = dict(explicit_initial_slot_values or {})
    if any(type(slot_id) is not str or not slot_id for slot_id in explicit_values):
        raise ValueError("selected_method_fixture_explicit_initial_values_invalid")
    if persistent_stock_slot is not None and explicit_values:
        raise ValueError("selected_method_fixture_prestate_profile_unsupported")
    if model_input_port_declaration_builder is not None and not declared:
        raise ValueError("selected_method_fixture_declared_extra_ports_required")
    owns_store = store is None
    store = FileSystemCAS(tmp_path / "cas") if store is None else store
    MethodRegistry.get_instance().register(method_class, override=True)
    signature = method_class.signature
    if type(method_instances) is not int or not 1 <= method_instances <= 2:
        raise ValueError("selected_method_fixture_profile_unsupported")
    if method_input_slots is not None:
        if (
            type(method_input_slots) is not tuple
            or not 1 <= len(method_input_slots) <= 2
            or any(
                type(slot) is not str or not slot or slot != slot.strip()
                for slot in method_input_slots
            )
            or len(set(method_input_slots)) != len(method_input_slots)
            or method_input_slot != "period_flow"
            or (method_instances != 1 and method_instances != len(method_input_slots))
        ):
            raise ValueError("selected_method_fixture_distinct_slots_unsupported")
        method_instances = len(method_input_slots)
        mapped = True
        instance_slots = method_input_slots
    else:
        instance_slots = (method_input_slot,) * method_instances
    unique_input_slots = tuple(dict.fromkeys(instance_slots))
    if model_input_definition_refs is not None:
        if not isinstance(model_input_definition_refs, Mapping) or set(
            model_input_definition_refs
        ) != set(unique_input_slots):
            raise ValueError("selected_method_fixture_definition_slot_scope_mismatch")
        for definition_ref in model_input_definition_refs.values():
            if type(definition_ref) is not VariableSemanticDefinitionRef:
                raise TypeError("selected_method_fixture_definition_ref_untyped")
            validate_core_model_json_artifact(VariableSemanticDefinition, store, definition_ref)
    if (
        type(method_instances) is not int
        or method_instances < 1
        or method_instances > 2
        or ((method_input_slot != "period_flow" or method_instances > 1) and not mapped)
        or (mapped and {slot.name for slot in signature.input_slots} != {"period_flow"})
        or type(income_values) is not tuple
        or not income_values
        or any(type(value) is not int for value in income_values)
    ):
        raise ValueError("selected_method_fixture_profile_unsupported")
    slots = dict(DEFAULT_SLOT_REGISTRY.slots)
    for slot_id in unique_input_slots:
        slots[slot_id] = slots["government.balance"].model_copy(
            update={
                "slot_id": slot_id,
                "state_path": None,
                "kind": SlotKind.FLOW,
                "dtype": "float64",
                "shape": [],
                "description": "One selected scalar total flow over the declared period.",
            }
        )
    if persistent_stock_slot is not None:
        if (
            type(persistent_stock_slot) is not str
            or not persistent_stock_slot
            or persistent_stock_slot in slots
        ):
            raise ValueError("selected_method_fixture_persistent_stock_invalid")
        slots[persistent_stock_slot] = slots["government.balance"].model_copy(
            update={
                "slot_id": persistent_stock_slot,
                "state_path": None,
                "kind": SlotKind.STOCK,
                "dtype": "float32",
                "shape": [],
                "description": "Accumulated model-owned scalar period flows.",
            }
        )
    units_registry = DEFAULT_UNITS_REGISTRY
    if money_unit is not None:
        units_registry = DEFAULT_UNITS_REGISTRY.model_copy(
            update={"units": {**DEFAULT_UNITS_REGISTRY.units, "usd": money_unit}}
        )
    registry = build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots=slots),
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=DEFAULT_MECHANISM_REGISTRY,
        constraint_registry=DEFAULT_CONSTRAINT_REGISTRY,
        selector_field_registry=DEFAULT_SELECTOR_FIELD_REGISTRY,
        metric_registry=DEFAULT_METRIC_REGISTRY,
        units_registry=units_registry,
        return_selected_profile=True,
    )
    explicit_rules = []
    explicit_paths = {}
    if persistent_stock_slot is None:
        source_payload: dict[str, Any] = {"agents": {"income": list(income_values)}}
        if opening_balance_usd is not None:
            source_payload["government_balance"] = opening_balance_usd
        for index, (slot_id, value) in enumerate(sorted(explicit_values.items())):
            slot = slots.get(slot_id)
            if slot is None or not slot.state_path:
                raise ValueError("selected_method_fixture_explicit_initial_slot_invalid")
            path = slot.state_path.split(".")
            target = source_payload
            for field in path[:-1]:
                child = target.setdefault(field, {})
                if not isinstance(child, dict):
                    raise ValueError("selected_method_fixture_explicit_initial_source_overlap")
                target = child
            if path[-1] in target:
                raise ValueError("selected_method_fixture_explicit_initial_source_overlap")
            target[path[-1]] = value
            explicit_paths[slot_id] = slot.state_path
            explicit_rules.append(
                FoundryInputBindingRule(
                    binding_id=f"explicit-initial-{index}",
                    source_path=slot.state_path,
                    target_slot_id=slot_id,
                )
            )
        source_ref = store.put_json(
            source_payload,
            PutOptions(kind="tests.selected_method_prestate", media_type="application/json"),
            **({"canon_spec": CanonSpec(forbid_floats=False)} if explicit_values else {}),
            return_selected_profile=True,
        )
    else:
        import jax.numpy as jnp
        import numpy as np

        from polisyos.foundry.contracts.state import GlobalState
        from polisyos.foundry.execute._internal.snapshots import put_state_snapshot
        from polisyos.foundry.model_state_slots import (
            bind_model_state,
            write_model_scalar_state_slot,
        )

        state = GlobalState.empty(n_agents=len(income_values), n_firms=1)
        state = state.replace(
            agents=state.agents.replace(income=jnp.asarray(income_values, dtype=jnp.float32))
        )
        bound = bind_model_state(
            state,
            selected_registry_bundle_ref=registry.bundle_ref,
            store=store,
            slot_ids=(persistent_stock_slot,),
        )
        if persistent_stock_value is not None:
            bound = write_model_scalar_state_slot(
                bound,
                slot_id=persistent_stock_slot,
                value=np.asarray(persistent_stock_value, dtype=np.float32),
                selected_registry_bundle_ref=registry.bundle_ref,
                selected_layout_sha256=bound.layout.layout_sha256,
            )
        source_ref = put_state_snapshot(store, state=bound, return_selected_profile=True)
    snapshot = DataSnapshot(
        data_ref=source_ref,
        **({"stats": {"snapshot_id": snapshot_id}} if snapshot_id is not None else {}),
    )
    snapshot_ref = store.put_json(
        snapshot,
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=DataSnapshot.ARTIFACT_SCHEMA_NAME, version="0.2.0"),
            inputs=[input_ref_from_artifact_ref(source_ref, role="data_ref")],
        ),
        return_selected_profile=True,
    )
    initial = build_input_bindings(
        store,
        data_snapshot_ref=snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
        rules=[]
        if persistent_stock_slot is not None
        else [
            *(
                [
                    FoundryInputBindingRule(
                        binding_id="opening-stock",
                        source_path="government_balance",
                        target_slot_id="government.balance",
                    )
                ]
                if opening_balance_usd is not None
                else []
            ),
            FoundryInputBindingRule(
                binding_id="one-community",
                source_path="agents.income",
                target_slot_id="agents.income",
            ),
            *explicit_rules,
        ],
        **(
            {"notes": [f"world_model_record_snapshot_id:{snapshot_id}"]}
            if snapshot_id is not None
            else {}
        ),
        return_selected_profile=True,
    )
    if explicit_paths and set(
        reconcile_explicit_initial_binding_slots(
            store,
            input_bindings_ref=initial.input_bindings_ref,
            expected_state_paths=explicit_paths,
        )
    ) != set(explicit_paths):
        raise ValueError("selected_method_fixture_explicit_initial_values_not_exact")
    money = money_unit or MoneyUnit(currency="USD", nominal_year=2024, price_base="current")
    profile = MeasurementBindingProfile(
        schema_version="polisyos.catalog.measurement_binding_profile.v3",
        profile_id="fixture.selected_method_flow",
        revision="1",
        required_axes=(
            MeasurementAxis.QUANTITY_KIND,
            MeasurementAxis.MEASURE_FORM,
            MeasurementAxis.UNIT_ID,
            MeasurementAxis.TIME_SUPPORT,
            MeasurementAxis.TEMPORAL_GRANULARITY,
            MeasurementAxis.AGGREGATION,
            MeasurementAxis.GRAIN,
            MeasurementAxis.POPULATION_REF,
            MeasurementAxis.MONEY_UNIT,
        ),
    )
    profile_ref = None
    ports = []
    metadata_by_slot: dict[str, dict[str, Any]] = {}
    for index, slot_id in enumerate(unique_input_slots):
        if model_input_definition_refs is None:
            target_ref, _ = _definition(
                store,
                "aggregate-period-flow"
                if len(unique_input_slots) == 1
                else f"aggregate-period-flow-{index}",
            )
        else:
            target_ref = model_input_definition_refs[slot_id]
        representation_ref, representation = _representation(
            store, target_ref, population="population:government", money=money
        )
        if profile_ref is None:
            profile_ref = MeasurementBindingProfileRef.model_validate(
                _put_contract(store, profile, version="3.0").model_dump()
            )
        port = ModelInputPort(
            port_id="period-flow" if len(unique_input_slots) == 1 else f"period-flow-{index}",
            slot_id=slot_id,
            carrier="method_input",
            unit_id="usd",
            purpose="simulation_input",
            semantic_definition_ref=target_ref,
            representation_ref=representation_ref,
            binding_profile_ref=profile_ref,
            scope=scope
            or ModelInputScope(
                population_ref="population:government",
                geography_ref="UA",
                jurisdiction_ref="jurisdiction:fixture",
                period_start=date(2024, 1, 1),
                period_end=date(2024, 12, 31),
                time_role="observation_time",
                period_basis="calendar_year",
            ),
            physical_encoding=ModelInputPhysicalEncoding(
                shape=shape, dtype="float64", max_absolute_error=Decimal("0")
            ),
            **(
                {"period_step_profile": ModelInputPeriodStepProfile()}
                if period_step_profile
                else {}
            ),
        )
        ports.append(port)
        metadata_by_slot[slot_id] = {
            "port": port,
            "target_ref": target_ref,
            "representation_ref": representation_ref,
            "representation": representation,
            "profile_ref": profile_ref,
            "money": money,
        }
    if model_input_port_declaration_builder is not None:
        extra_declaration = load_model_input_port_declaration(
            store, model_input_port_declaration_builder(store)
        )
        ports.extend(extra_declaration.ports)
    declaration_ref = (
        persist_model_input_port_declaration(
            store,
            ModelInputPortDeclaration(
                schema_version="1.2" if period_step_profile else "1.1", ports=tuple(ports)
            ),
        )
        if declared
        else None
    )
    model = ModelSpec(
        model_id="selected_method_input",
        data_snapshot_ref=str(snapshot_ref.artifact_id),
        registry_bundle_ref=str(registry.bundle_ref.artifact_id),
        time_semantics=(
            TimeSemantics(frequency=TimeFrequency.YEAR, start_date="2024-01-01", step_count=1)
            if time_semantics == "default"
            else time_semantics
        ),
        notes=[
            "government.balance is accumulated period flow since the model origin, not cash on hand.",
            "The model is a synthetic candidate; empirical status is not established.",
        ],
    )
    if declaration_ref is not None:
        model = ModelSpec.model_validate(
            model.model_dump(mode="python")
            | {
                "schema_version": "1.1",
                "model_input_port_declaration_ref": ModelInputPortDeclarationRef.model_validate(
                    declaration_ref.model_dump(mode="python")
                ),
            }
        )
    trinity = TrinityBundle(
        problem_frame=ProblemFrame(problem_id="selected_method_input", domain=ProblemDomain.FISCAL),
        policy_spec=(
            PolicySpec(policy_id="selected_method_input", interventions=[])
            if policy_spec is None
            else policy_spec
        ),
        model_spec=model,
    )
    candidate_ref = persist_policy_candidate_schema(
        store,
        PolicyCandidateSchema(
            candidate_id="selected_method_input",
            trinity_bundle=trinity,
            target_population=TargetPopulationSpec(
                population_id="government",
                description="One synthetic aggregate government community.",
            ),
        ),
        inputs=[
            input_ref_from_artifact_ref(snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(registry.bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    trinity_inputs = [input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")]
    if declaration_ref is not None:
        trinity_inputs.append(
            input_ref_from_artifact_ref(declaration_ref, role="model_input_port_declaration")
        )
    trinity_ref = ArtifactRef.model_validate(
        persist_trinity_bundle_artifact(
            ensure_ir_artifact_store(store), trinity, inputs=trinity_inputs
        ).model_dump(mode="python")
    )
    selected_plan = ExecutionPlan(
        schema_version="1.2" if mapped else "1.1",
        plan_id="selected-method-input",
        method_dag=[
            MethodDagNode(
                node_id=(
                    "period_flow_node" if method_instances == 1 else f"period_flow_node_{index}"
                ),
                method_fqn=signature.fqn,
                method_version=signature.version,
                backend=signature.execution_backend.value,
                params={"target_slot": persistent_stock_slot or "government.balance"},
                reads_slots=sorted(slot.name for slot in signature.input_slots),
                writes_slots=sorted(slot.name for slot in signature.output_slots),
                state_writes=list(state_writes),
                **(
                    {
                        "input_ports": {
                            "period_flow": {
                                "source_kind": "registry_slot",
                                "slot_id": instance_slots[index],
                            }
                        }
                    }
                    if mapped
                    else {}
                ),
            )
            for index in range(method_instances)
        ],
    )
    plan_ref = store.put_json(
        selected_plan,
        PutOptions(
            kind="scientist.execution_plan",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.core.ExecutionPlan", version=selected_plan.schema_version
            ),
            inputs=[input_ref_from_artifact_ref(trinity_ref, role="policy_candidate")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    compiled = compile_foundry(
        store,
        CompileRequest(
            schema_version="1.2",
            input_kind="trinity",
            policy_ref=trinity_ref,
            registry_bundle_ref=registry.bundle_ref,
            method_execution_plan_ref=ExecutionPlanRef.model_validate(plan_ref.model_dump()),
            return_selected_profile=True,
        ),
    )
    if not compiled.ok or compiled.exec_plan_ref is None:
        raise AssertionError(f"selected_method_fixture_compile_failed:{compiled.notes!r}")
    (program_ref,) = (item.ref for item in compiled.derived_refs if item.role == "program_graph")
    return (
        ProgramGraphTaxSubsidyInputCase(
            store=store,
            store_root=store.root,
            source_ref=source_ref,
            data_snapshot_ref=snapshot_ref,
            registry_bundle_ref=registry.bundle_ref,
            input_bindings_ref=initial.input_bindings_ref,
            bound_state_snapshot_ref=initial.bound_state_snapshot_ref,
            policy_candidate_ref=candidate_ref,
            trinity_ref=trinity_ref,
            compile_report_ref=compiled.compile_report_ref,
            exec_plan_ref=compiled.exec_plan_ref,
            program_graph_ref=program_ref,
            model_input_port_declaration_ref=declaration_ref,
            _owns_store=owns_store,
        ),
        (
            metadata_by_slot[unique_input_slots[0]]
            if len(unique_input_slots) == 1
            else {"method_inputs_by_slot": metadata_by_slot}
        ),
    )
