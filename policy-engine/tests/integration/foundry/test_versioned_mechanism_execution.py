"""Keep compiled mechanism execution bound to the selected registry implementation."""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts.foundry import (
    CompileRequest,
    CompileResult,
    ExecPlan,
    ExecPlanRef,
    ExecuteRequest,
    FoundryCompileConfig,
    FoundryInputBindingsRef,
    ProgramGraph,
    SimulationResult,
)
from polisyos.foundry._internal.quickstart import (
    build_default_registry_bundle,
    build_trivial_trinity_bundle,
    prepare_trivial_input_bindings,
    put_trivial_trinity_bundle,
)
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.contracts.fidelity import FidelityLevel
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.foundry.execute.executor import load_state_snapshot
from polisyos.foundry.execute.mechanisms import IncomeTax
from polisyos.foundry.methods.catalog.mechanism.runtime import IncomeTaxMechanismMethod
from polisyos.foundry.methods.catalog.mechanism.runtime_registry import (
    LOWERED_MECHANISM_PAYLOAD_SCHEMA,
    RuntimeMechanismSelectionError,
    create_mechanism_from_spec,
    read_mechanism_executable_binding,
    select_mechanism_executable_binding,
    validate_lowered_mechanism_payload_profile,
)
from polisyos.foundry.methods.selection.registry import registry_scope
from polisyos.ir.governance import SelectorPredicate
from polisyos.ir.kernel.mechanisms import DEFAULT_MECHANISM_REGISTRY, ParamSpec, ParamType
from polisyos.ir.model_layer import SelectorOperator


class KernelV2(IncomeTax):
    """Return a distinguishable numerical result from the normal tax operation."""

    def __init__(self, rate: float, n_agents: int, **kwargs: Any) -> None:
        super().__init__(rate * 5, n_agents, **kwargs)


class KernelV10(IncomeTax):
    """Provide a separate latest version under semantic version ordering."""

    def __init__(self, rate: float, n_agents: int, **kwargs: Any) -> None:
        super().__init__(rate * 2, n_agents, **kwargs)


class TaxV2(IncomeTaxMechanismMethod):
    """Register a consistent eager version for the same runtime type."""

    signature = replace(IncomeTaxMechanismMethod.signature, version="2.0.0")
    runtime_mechanism_class_path = f"{__name__}:KernelV2"


class TaxV10(IncomeTaxMechanismMethod):
    """Register a version that is semantically later than v2."""

    signature = replace(IncomeTaxMechanismMethod.signature, version="10.0.0")
    runtime_mechanism_class_path = f"{__name__}:KernelV10"


class OtherNamespaceTax(TaxV2):
    """Create a separate lineage for the same type, with incompatible fidelity."""

    signature = replace(TaxV2.signature, namespace="zz.selected_mechanism_test")
    supported_runtime_fidelities = (FidelityLevel.HARD_DISCRETE,)
    hybrid_default_runtime_fidelity = FidelityLevel.HARD_DISCRETE


class TaxV2HardOnly(TaxV2):
    """Model drift in the supported fidelity of the same registered version."""

    supported_runtime_fidelities = (FidelityLevel.HARD_DISCRETE,)
    hybrid_default_runtime_fidelity = FidelityLevel.HARD_DISCRETE


class UnrelatedTax(TaxV2):
    """Grow the registry with an unrelated runtime type."""

    signature = replace(TaxV2.signature, namespace="unrelated_mechanism_test")
    runtime_mechanism_type = "unrelated_income_tax"


def _compiled_input(
    store: FileSystemCAS,
) -> tuple[CompileRequest, FoundryInputBindingsRef]:
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    authored = build_trivial_trinity_bundle(str(registry.bundle_ref.artifact_id))
    (tax,) = authored.policy_spec.interventions
    target = SelectorPredicate(field="income", operator=SelectorOperator.GREATER_EQUAL, value=0)
    policy = authored.policy_spec.model_copy(
        update={"interventions": [tax.model_copy(update={"target": target})]}
    )
    bundle = authored.model_copy(update={"policy_spec": policy})
    request = CompileRequest(
        input_kind="trinity",
        policy_ref=put_trivial_trinity_bundle(store, bundle),
        registry_bundle_ref=registry.bundle_ref,
        compile_config=FoundryCompileConfig(jit=False, estimate_n_agents=2, estimate_time_steps=1),
        return_selected_profile=True,
    )
    bindings = prepare_trivial_input_bindings(
        store, registry.bundle_ref, n_agents=2, n_firms=1, agent_income=100
    )
    return request, bindings


def _plan(compiled: CompileResult) -> ExecPlanRef:
    assert compiled.ok, compiled.notes
    assert compiled.exec_plan_ref is not None
    return compiled.exec_plan_ref


def _payload(reader: FileSystemCAS, plan_ref: ExecPlanRef) -> dict[str, Any]:
    plan = validate_core_model_json_artifact(ExecPlan, reader, plan_ref)
    graph = validate_core_model_json_artifact(ProgramGraph, reader, plan.program_ref)
    (node,) = [node for node in graph.nodes if node.mechanism_type == "income_tax"]
    assert node.params_ref is not None
    assert reader.get_manifest(node.params_ref).artifact_schema == LOWERED_MECHANISM_PAYLOAD_SCHEMA
    payload = load_core_json_artifact(reader, node.params_ref)
    assert isinstance(payload, dict)
    return payload


def _execute_request(
    plan: ExecPlanRef, registry: ArtifactRef, bindings: FoundryInputBindingsRef
) -> ExecuteRequest:
    return ExecuteRequest(
        exec_plan_ref=plan, registry_bundle_ref=registry, input_bindings_ref=bindings
    )


def _balance(
    reader: FileSystemCAS,
    plan: ExecPlanRef,
    registry: ArtifactRef,
    bindings: FoundryInputBindingsRef,
) -> float:
    result = execute_foundry(reader, _execute_request(plan, registry, bindings))
    assert result.ok, result.notes
    assert result.simulation_result_ref is not None
    consumer = FileSystemCAS(reader.root)
    saved = validate_core_model_json_artifact(
        SimulationResult, consumer, result.simulation_result_ref
    )
    assert saved.state_snapshot_ref is not None
    state = load_state_snapshot(consumer, snapshot_ref=saved.state_snapshot_ref)
    return float(state.government_balance)


@pytest.mark.integration
@pytest.mark.parametrize("growth_order", [(TaxV2, TaxV10), (TaxV10, TaxV2)])
def test_fresh_executor_keeps_previous_version_and_new_plan_selects_semver_latest(
    tmp_path: Path, growth_order: tuple[type, type]
) -> None:
    """The old plan still executes v1 after registry growth in either order."""
    writer = FileSystemCAS(tmp_path / "cas")
    with registry_scope():
        request, bindings = _compiled_input(writer)
        original = _plan(compile_foundry(writer, request))
    registry_ref = request.registry_bundle_ref
    assert registry_ref is not None
    with registry_scope() as registry:
        for method in growth_order:
            registry.register(method)
        registry.register(UnrelatedTax)
        reader = FileSystemCAS(writer.root)
        current = _plan(compile_foundry(reader, request))
        assert original != current
        old_binding = read_mechanism_executable_binding(_payload(reader, original))
        current_binding = read_mechanism_executable_binding(_payload(reader, current))
        assert old_binding is not None and current_binding is not None
        assert old_binding.method_fqn == IncomeTaxMechanismMethod.signature.fqn
        assert current_binding.method_fqn == TaxV10.signature.fqn
        assert _balance(reader, original, registry_ref, bindings) == 20
        assert _balance(reader, current, registry_ref, bindings) == 40


@pytest.mark.integration
def test_namespace_collision_refuses_unpinned_selection_but_preserves_old_exact_binding(
    tmp_path: Path,
) -> None:
    """An incompatible sibling does not replace an existing author-selected version."""
    writer = FileSystemCAS(tmp_path / "cas")
    with registry_scope():
        request, bindings = _compiled_input(writer)
        original = _plan(compile_foundry(writer, request))
        assert type(create_mechanism_from_spec("income_tax", {"rate": 0.1}, 2)) is IncomeTax
    registry_ref = request.registry_bundle_ref
    assert registry_ref is not None
    with registry_scope() as registry:
        registry.register(OtherNamespaceTax)
        reader = FileSystemCAS(writer.root)
        recompiled = compile_foundry(reader, request)
        assert not recompiled.ok
        assert any("runtime_mechanism_lineage_ambiguous" in note for note in recompiled.notes)
        with pytest.raises(RuntimeMechanismSelectionError, match="unpinned_ambiguous"):
            create_mechanism_from_spec("income_tax", {"rate": 0.1}, 2)
        assert _balance(reader, original, registry_ref, bindings) == 20


@pytest.mark.integration
@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ("imported_kernel", "runtime_mechanism_binding_drift"),
        ("fidelity", "runtime_mechanism_fidelity_unsupported"),
        ("absence", "runtime_mechanism_binding_unavailable"),
    ],
)
def test_selected_kernel_incompatibility_is_refused_before_any_simulation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, refusal: str
) -> None:
    """The selected binding needs the same kernel and its admitted fidelity."""
    writer = FileSystemCAS(tmp_path / "cas")
    with registry_scope() as registry:
        registry.register(TaxV2)
        request, bindings = _compiled_input(writer)
        original = _plan(compile_foundry(writer, request))
    registry_ref = request.registry_bundle_ref
    assert registry_ref is not None
    with registry_scope() as registry:
        if change == "imported_kernel":
            registry.register(TaxV2)
            monkeypatch.setattr(sys.modules[__name__], "KernelV2", KernelV10)
        if change == "fidelity":
            registry.register(TaxV2HardOnly)
        reader = FileSystemCAS(writer.root)
        result = execute_foundry(reader, _execute_request(original, registry_ref, bindings))
        assert not result.ok
        assert result.simulation_result_ref is None
        assert refusal in result.notes


def test_pinned_payload_refuses_removed_binding() -> None:
    """Removal of the binding cannot become a legacy decode on a pinned profile."""
    with pytest.raises(RuntimeMechanismSelectionError, match="payload_profile_mismatch"):
        validate_lowered_mechanism_payload_profile(
            {"mechanism_id": "income_tax", "selected_fidelity": "fluid"},
            LOWERED_MECHANISM_PAYLOAD_SCHEMA,
        )


def test_parameter_cannot_override_the_selected_runtime_fidelity() -> None:
    """A custom declared parameter still has to agree with the pinned invocation."""
    base_spec = DEFAULT_MECHANISM_REGISTRY.mechanisms["income_tax"]
    spec = base_spec.model_copy(
        update={
            "params": {
                **base_spec.params,
                "fidelity": ParamSpec(param_id="fidelity", value_type=ParamType.STRING),
            }
        }
    )
    with registry_scope():
        binding, fidelity = select_mechanism_executable_binding("income_tax", None)
        with pytest.raises(RuntimeMechanismSelectionError, match="binding_fidelity_conflict"):
            create_mechanism_from_spec(
                "income_tax",
                {"rate": 0.1, "fidelity": "hard"},
                2,
                mechanism_spec=spec,
                selected_fidelity=fidelity,
                executable_binding=binding,
            )
