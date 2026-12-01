from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.components import DuplicateComponentIdPolicy
from polisyos.foundry.extensions import (
    UnboundFoundryDiscoveryInputError,
    bootstrap_builtin_foundry_method_family,
    bootstrap_foundry_method_registry,
    build_foundry_method_components_index,
    component_for_method,
)
from polisyos.foundry.extensions._builtin_loader import builtin_foundry_method_components
from polisyos.foundry.methods import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodMetadata,
    MethodSignature,
    SlotSpec,
    SlotType,
    Unit,
)
from polisyos.foundry.methods.registry import registry_scope


@dataclass(frozen=True)
class _UnboundEntryPoint:
    name: str
    value: str
    component: object
    module: str = "unbound_plugin"
    attr: str = "plugin"
    dist: None = None

    def load(self) -> object:
        return self.component


def test_builtin_loader_exposes_methods_as_components() -> None:
    components = builtin_foundry_method_components(["mechanism"])

    assert len(components) == 5
    assert str(components[0].metadata.component_id).startswith("mechanism.runtime.")
    assert all(component.metadata.kind.value == "foundry_method" for component in components)
    assert all(
        component.create().signature.fqn == str(component.metadata.component_id)
        for component in components
    )


def test_bootstrap_registers_builtin_components_through_bridge() -> None:
    index, discovery_report = build_foundry_method_components_index(
        include_builtins=False,
        include_entry_points=False,
        include_dev_scan=False,
        builtin_loaders=[
            (
                "test:mechanism_components",
                lambda: builtin_foundry_method_components(["mechanism"]),
            )
        ],
        duplicate_policy=DuplicateComponentIdPolicy.WARN,
    )

    with registry_scope() as registry:
        report = bootstrap_foundry_method_registry(registry, components_index=index)

        assert discovery_report.errors == []
        assert report.errors == []
        assert report.registered == [
            "mechanism.runtime.adaptive_agent@1.0.0",
            "mechanism.runtime.income_tax@1.0.0",
            "mechanism.runtime.labor_market@1.0.0",
            "mechanism.runtime.queue@1.0.0",
            "mechanism.runtime.tax_subsidy@1.0.0",
        ]
        assert registry.get("mechanism.runtime.income_tax@1.0.0").signature.name == "income_tax"


def test_family_bootstrap_uses_canonical_component_bridge() -> None:
    with registry_scope() as registry:
        report = bootstrap_builtin_foundry_method_family("mechanism", registry)

        assert report.errors == []
        assert report.discovery_errors == []
        assert report.components_total == 5
        assert "mechanism.runtime.queue@1.0.0" in report.registered
        assert registry.get("mechanism.runtime.queue@1.0.0").signature.name == "queue"


def test_controlled_registry_cache_reopens_current_declarations_in_fresh_processes(
    tmp_path: Path,
) -> None:
    """Use the owned cache through the builtin admission, exact selector and restricted NumPy dispatch."""
    script = r"""
import json
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np

from polisyos.foundry.methods import (
    controlled_builtin_foundry_method_registry_scope,
    resolve_selected_method,
    resolve_selected_method_entry,
)
from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.backends.numpy_runner import NumpyRunner
from polisyos.foundry.methods.catalog.policy.accounting import PeriodFlowToStock
from polisyos.foundry.methods.catalog.policy.evaluation import ExAnteSimulationEstimator
from polisyos.foundry.methods.exceptions import LawViolationError
from polisyos.foundry.methods.registry import get_registry
from polisyos.foundry.methods.selection.history import SelectionHistoryStore

path, phase = Path(sys.argv[1]), sys.argv[2]
original_signature = PeriodFlowToStock.signature
metadata_changed = phase in {"metadata_drift", "bounds_drift", "read_drift"}
bounds_changed = phase in {"bounds_drift", "read_drift"}
if metadata_changed:
    PeriodFlowToStock.metadata = replace(
        PeriodFlowToStock.metadata, when_to_use="Changed method selection guidance"
    )
if bounds_changed:
    (slot,) = original_signature.input_slots
    PeriodFlowToStock.signature = replace(
        original_signature, input_slots=frozenset({replace(slot, bounds=(-8.0, 8.0))})
    )
assert PeriodFlowToStock.signature.stable_digest() == original_signature.stable_digest()

cache_hit = phase in {"read", "read_drift"}
with controlled_builtin_foundry_method_registry_scope(registry_cache_path=path) as (registry, report):
    assert get_registry() is registry
    assert report.success and report.discovery_manifest.is_bound
    assert len(registry) == len(report.discovery_manifest.components) > 0
    fqn = "policy.accounting.period_flow_to_stock@1.0.0"
    entry = resolve_selected_method_entry(fqn, registry=registry)
    assert entry is not None
    assert entry.metadata.when_to_use == PeriodFlowToStock.metadata.when_to_use
    assert entry.signature == PeriodFlowToStock.signature
    assert (entry.signature is not PeriodFlowToStock.signature) == cache_hit
    (selected_slot,) = entry.signature.input_slots
    assert selected_slot.bounds == ((-8.0, 8.0) if bounds_changed else (None, None))
    assert entry.signature.patch_targets == PeriodFlowToStock.signature.patch_targets
    assert entry.signature.patch_targets
    method = resolve_selected_method(fqn, registry=registry)
    assert method is PeriodFlowToStock

    if cache_hit:
        assert method.pure_step(
            {"period_flow": np.float64(4.25)}, {"target_slot": "stock"}
        ) == {"result": 4.25, "patch_records": {"stock": [{"delta": 4.25}]}}
        ex_ante_fqn = ExAnteSimulationEstimator.signature.fqn
        ex_ante = resolve_selected_method(ex_ante_fqn, registry=registry)
        ex_ante_signature = registry.get_signature(ex_ante_fqn)
        assert ex_ante is ExAnteSimulationEstimator and ex_ante_signature is not ex_ante.signature
        history_path = path.with_name(f"{phase}-executions.jsonl")
        history = SelectionHistoryStore(persist_path=history_path, auto_persist=True)
        dispatcher = MethodDispatcher(runtime_history=history, enable_runtime_selection=False)
        dispatcher.register_runner(NumpyRunner())
        result = dispatcher.dispatch(
            method_class=ex_ante,
            signature=ex_ante_signature,
            state={
                "baseline": np.asarray([10.0, 20.0, 40.0]),
                "scenario": np.asarray([11.0, 18.0, 44.0]),
            },
            params={},
            seed=7,
        )
        assert result.output["result"]["mean_change"] == 1.0
        assert result.restricted_invocation.status == "verified"
        reopened_history = SelectionHistoryStore(persist_path=history_path)
        assert reopened_history.import_jsonl() == 1
        (record,) = reopened_history.all_records()
        assert record.method_fqn == ex_ante_fqn and record.success
        assert record.data_characteristics["backend"] == "numpy"
        try:
            method.pure_step(entry.signature, {})
        except LawViolationError as exc:
            assert exc.law == "F"
        else:
            raise AssertionError("strict runtime accepted a Foundry signature as method input")

    print(json.dumps({
        "status": report.registry_cache_status,
        "discovery": report.discovery_manifest.manifest_id,
        "registry_count": len(registry),
    }))
"""
    product_root = Path(__file__).resolve().parents[4]
    env = {
        **os.environ,
        "PYTHONPATH": str(product_root / "src"),
        "POLISYOS_STRICT": "1",
        "FOUNDRY_SHAPE_CHECK": "0",
    }
    path = tmp_path / "registry.sqlite"
    manifest_id = None
    for phase, expected in (
        ("write", "refreshed"),
        ("read", "hit"),
        ("metadata_drift", "refreshed"),
        ("bounds_drift", "refreshed"),
        ("read_drift", "hit"),
    ):
        run = subprocess.run(  # noqa: S603 - fixed Python and local fixture paths
            [sys.executable, "-B", "-c", script, str(path), phase],
            cwd=product_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert run.returncode == 0, run.stdout + run.stderr
        summary = json.loads(run.stdout.splitlines()[-1])
        assert summary["status"] == expected
        if manifest_id is None:
            manifest_id = summary["discovery"]
        assert summary["discovery"] == manifest_id


def test_component_for_method_is_external_author_contract() -> None:
    unit = Unit("dimensionless", "1")

    class ExternalMethod:
        signature = MethodSignature(
            name="demo",
            namespace="external.method",
            version="1.0.0",
            input_slots=frozenset({SlotSpec("x", SlotType.SCALAR, unit)}),
            output_slots=frozenset({SlotSpec("y", SlotType.SCALAR, unit)}),
            parameters=(),
            fidelity=FidelityLevel.LOW,
            complexity=ComplexityClass.O_1,
            backend=ComputeBackend.NUMPY,
            supports_jit=False,
            supports_vmap=False,
            supports_grad=False,
        )
        metadata = MethodMetadata(description="External demo method")

        @staticmethod
        def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> Mapping[str, Any]:
            del params
            return {"y": state["x"]}

    plugin = component_for_method(ExternalMethod, domains=["external"])

    with registry_scope() as registry:
        registered = registry.register(plugin.create())

    assert registered == "external.method.demo@1.0.0"
    assert str(plugin.metadata.component_id) == registered
    assert plugin.metadata.abi_targets == {"foundry_methods_api": ">=3.5.0,<4.0.0"}


def test_foundry_bootstrap_fails_closed_before_registering_unbound_entry_point(
    monkeypatch,
) -> None:
    unit = Unit("dimensionless", "1")

    class UnboundMethod:
        signature = MethodSignature(
            name="unbound",
            namespace="external.method",
            version="1.0.0",
            input_slots=frozenset({SlotSpec("x", SlotType.SCALAR, unit)}),
            output_slots=frozenset({SlotSpec("y", SlotType.SCALAR, unit)}),
            parameters=(),
            fidelity=FidelityLevel.LOW,
            complexity=ComplexityClass.O_1,
            backend=ComputeBackend.NUMPY,
            supports_jit=False,
            supports_vmap=False,
            supports_grad=False,
        )
        metadata = MethodMetadata(description="Unbound entry-point method")

        @staticmethod
        def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> Mapping[str, Any]:
            del params
            return {"y": state["x"]}

    plugin = component_for_method(UnboundMethod, domains=["external"])
    entry_point = _UnboundEntryPoint(
        name="external.method.unbound",
        value="unbound_plugin:plugin",
        component=plugin,
    )
    monkeypatch.setattr(
        "polisyos.core.components.discovery.list_entry_points",
        lambda *, group: [entry_point],
    )

    with registry_scope() as registry:
        with pytest.raises(
            UnboundFoundryDiscoveryInputError,
            match="entry_point_distribution_identity_not_established",
        ):
            bootstrap_foundry_method_registry(
                registry,
                include_builtins=False,
                include_entry_points=True,
                include_dev_scan=False,
                require_bound_discovery_manifest=True,
            )
        assert registry.list_all() == []


def test_foundry_bootstrap_fails_closed_on_declared_missing_dev_root(
    tmp_path: Path,
) -> None:
    missing_root = tmp_path / "declared-missing-pack-root"

    with registry_scope() as registry:
        with pytest.raises(
            UnboundFoundryDiscoveryInputError,
            match="dev_scan_root_not_found",
        ):
            bootstrap_foundry_method_registry(
                registry,
                include_builtins=False,
                include_entry_points=False,
                include_dev_scan=True,
                dev_scan_paths=[missing_root],
                require_bound_discovery_manifest=True,
            )
        assert registry.list_all() == []
