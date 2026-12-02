"""Compile and evaluate persisted thresholds in their registered units."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest

from polisyos.core.artifacts import ArtifactRef, validate_core_model_json_artifact
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.foundry import (
    CompileRequest,
    CompileResult,
    ConstraintReport,
    ExecuteRequest,
    FoundryCompileConfig,
    LoweredIR,
)
from polisyos.core.registry import build_registry_bundle, load_registry_bundle_content
from polisyos.foundry._internal.quickstart import (
    build_trivial_trinity_bundle,
    prepare_trivial_input_bindings,
    put_trivial_trinity_bundle,
)
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.foundry.validation.constraints_engine import check_constraints
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import ConstraintSpec
from polisyos.ir.kernel import (
    DEFAULT_MECHANISM_REGISTRY,
    DEFAULT_MERGE_RULE_REGISTRY,
    DEFAULT_SLOT_REGISTRY,
    ConstraintRegistry,
    SlotRegistry,
    UnitRef,
    UnitSpecType,
    UnitsRegistry,
)
from polisyos.ir.kernel.constraints import ConstraintSpec as RegistryConstraintSpec
from polisyos.ir.kernel.units import CountUnit, DurationUnit, MoneyUnit, RateUnit
from polisyos.ir.kernel.values import CountValue, DurationValue, MoneyValue, RateValue
from polisyos.ir.linker.reports import LinkIssueCode, LinkReport

_Threshold = MoneyValue | RateValue | CountValue | DurationValue
_UNIT_ID = "selected_threshold"
_SLOT_ID = "audit.threshold"


def _compile_constraint(
    store: FileSystemCAS,
    threshold: _Threshold,
    unit: UnitSpecType,
    *,
    operator: Literal["<=", ">="],
) -> tuple[CompileResult, ArtifactRef]:
    slots = SlotRegistry(
        slots={
            _SLOT_ID: DEFAULT_SLOT_REGISTRY.slots["government.balance"].model_copy(
                update={"slot_id": _SLOT_ID, "unit": UnitRef(unit_id=_UNIT_ID)}
            )
        }
    )
    registry = build_registry_bundle(
        store,
        slot_registry=slots,
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=DEFAULT_MECHANISM_REGISTRY,
        constraint_registry=ConstraintRegistry(
            constraints={
                "threshold": RegistryConstraintSpec(
                    constraint_id="threshold",
                    slot_id=_SLOT_ID,
                    unit_id=_UNIT_ID,
                    operator=operator,
                )
            }
        ),
        units_registry=UnitsRegistry(units={_UNIT_ID: unit}),
        return_selected_profile=True,
    )
    bundle = build_trivial_trinity_bundle(str(registry.bundle_ref.artifact_id))
    frame = bundle.problem_frame.model_copy(
        update={"hard_constraints": [ConstraintSpec(constraint_id="threshold", value=threshold)]}
    )
    bundle = bundle.model_copy(
        update={"problem_frame": frame, "policy_spec": PolicySpec(policy_id="threshold_policy")}
    )
    policy_ref = put_trivial_trinity_bundle(store, bundle)
    result = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=policy_ref,
            registry_bundle_ref=registry.bundle_ref,
            compile_config=FoundryCompileConfig(
                jit=False,
                estimate_n_agents=1,
                estimate_time_steps=1,
            ),
            return_selected_profile=True,
        ),
    )
    return result, registry.bundle_ref


@pytest.mark.integration
@pytest.mark.parametrize(
    ("threshold", "unit", "other_unit", "numeric"),
    [
        pytest.param(
            MoneyValue(amount=Decimal("10.25"), currency="USD", nominal_year=2023),
            MoneyUnit(currency="USD", nominal_year=2023),
            MoneyUnit(currency="USD", nominal_year=2024),
            Decimal("10.25"),
            id="money",
        ),
        pytest.param(
            RateValue(value=Decimal("25"), base="percent"),
            RateUnit(base="percent"),
            RateUnit(base="ratio"),
            Decimal("25"),
            id="rate",
        ),
        pytest.param(
            CountValue(value=2, label="person"),
            CountUnit(label="person"),
            CountUnit(label="household"),
            Decimal("2"),
            id="count",
        ),
        pytest.param(
            DurationValue(value=3, unit="month"),
            DurationUnit(unit="month"),
            DurationUnit(unit="quarter"),
            Decimal("3"),
            id="duration",
        ),
    ],
)
@pytest.mark.parametrize(("operator", "passes"), [("<=", True), (">=", False)])
def test_compile_and_execute_persisted_typed_threshold(
    tmp_path: Path,
    threshold: _Threshold,
    unit: UnitSpecType,
    other_unit: UnitSpecType,
    numeric: Decimal,
    operator: Literal["<=", ">="],
    passes: bool,
) -> None:
    """The executed graph and a fresh reader use the exact authored threshold."""
    writer = FileSystemCAS(tmp_path / "cas")
    compiled, registry_ref = _compile_constraint(writer, threshold, unit, operator=operator)
    assert compiled.ok, compiled.notes
    assert compiled.exec_plan_ref is not None
    input_ref = prepare_trivial_input_bindings(writer, registry_ref, n_agents=1, n_firms=1)
    reader = FileSystemCAS(writer.root)
    lowered_ref = next(item.ref for item in compiled.derived_refs if item.role == "lowered_ir")
    lowered = validate_core_model_json_artifact(LoweredIR, reader, lowered_ref)
    (constraint,) = lowered.constraints
    assert constraint.expected == threshold.model_dump(mode="json")
    assert constraint.unit_id == _UNIT_ID

    result = execute_foundry(
        reader,
        ExecuteRequest(
            exec_plan_ref=compiled.exec_plan_ref,
            input_bindings_ref=input_ref,
            registry_bundle_ref=registry_ref,
        ),
    )
    report_refs = [item.ref for item in result.derived_refs if item.role == "constraint_report"]
    assert len(report_refs) == 1, result.notes
    (report_ref,) = report_refs
    report = validate_core_model_json_artifact(ConstraintReport, reader, report_ref)
    assert result.ok is report.ok is passes
    assert (result.simulation_result_ref is not None) is passes
    assert ("hard_constraint_violation" in result.notes) is not passes
    (check,) = report.violations
    assert Decimal(check.expected) == numeric
    assert Decimal(check.actual) == 0
    assert check.violated is not passes

    if passes:
        registries = load_registry_bundle_content(reader, registry_ref)
        slots = registries.slot_registry
        state = SimpleNamespace(government_balance=0)
        assert check_constraints(
            constraints=[constraint.model_copy(update={"unit_id": None})],
            slot_registry=slots,
            units_registry=registries.units_registry,
            state=state,
        ).ok
        with pytest.raises(ValueError, match="threshold unit is not established"):
            check_constraints(
                constraints=[constraint.model_copy(update={"unit_id": ""})],
                slot_registry=slots,
                units_registry=registries.units_registry,
                state=state,
            )
        with pytest.raises(ValueError, match="threshold unit mismatch"):
            check_constraints(
                constraints=lowered.constraints,
                slot_registry=slots,
                units_registry=UnitsRegistry(units={_UNIT_ID: other_unit}),
                state=state,
            )
        with pytest.raises(ValueError, match="threshold unit is not established"):
            check_constraints(
                constraints=lowered.constraints,
                slot_registry=slots,
                state=state,
            )
        magnitude_key = "amount" if isinstance(threshold, MoneyValue) else "value"
        wrong_type = dict(constraint.expected)
        wrong_type[magnitude_key] = (
            numeric if isinstance(threshold, (MoneyValue, RateValue)) else str(numeric)
        )
        for malformed in ({"value": 0}, wrong_type):
            with pytest.raises(ValueError, match="invalid persisted threshold"):
                check_constraints(
                    constraints=[constraint.model_copy(update={"expected": malformed})],
                    slot_registry=slots,
                    units_registry=UnitsRegistry(units={_UNIT_ID: unit}),
                    state=state,
                )


def test_compile_refuses_eur_threshold_for_usd_slot(tmp_path: Path) -> None:
    """Currency mismatch is still refused by the original strict linker."""
    writer = FileSystemCAS(tmp_path / "cas")
    compiled, _ = _compile_constraint(
        writer,
        MoneyValue(amount=Decimal("1"), currency="EUR"),
        MoneyUnit(currency="USD"),
        operator=">=",
    )
    assert compiled.exec_plan_ref is None
    assert not compiled.ok and "link_failed" in compiled.notes
    reader = FileSystemCAS(writer.root)
    link_ref = next(item.ref for item in compiled.derived_refs if item.role == "link_report")
    report = validate_core_model_json_artifact(LinkReport, reader, link_ref)
    assert any(
        issue.code is LinkIssueCode.INCOMPATIBLE_CONSTRAINT
        and issue.data == {"expected": "USD", "actual": "EUR"}
        for issue in report.issues
    )
