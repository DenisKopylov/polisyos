from __future__ import annotations

from dataclasses import replace

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.registry import build_registry_bundle, load_registry_bundle_content
from polisyos.foundry.methods.base import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodPatchTargetContract,
    MethodSignature,
    ParameterSpec,
    SlotSpec,
    SlotType,
    Unit,
)
from polisyos.foundry.methods.types import validate_registered_method_input
from polisyos.foundry.methods.types.units import Units
from polisyos.ir.kernel import ConstraintRegistry, MechanismTypeRegistry
from polisyos.ir.kernel.merge_rules import DEFAULT_MERGE_RULE_REGISTRY
from polisyos.ir.kernel.slots import (
    SlotKind,
    SlotRegistry,
    SlotScope,
    SlotValueType,
)
from polisyos.ir.kernel.slots import (
    SlotSpec as RegistrySlotSpec,
)
from polisyos.ir.kernel.units import GenericUnit, MoneyUnit, RateUnit, UnitRef, UnitsRegistry


def _read_only_signature(*, unit: Unit | None = None, vector: bool = False) -> MethodSignature:
    return MethodSignature(
        name="read",
        namespace="tests.input_contract",
        version="1.0.0",
        input_slots=frozenset(
            {
                SlotSpec(
                    "local_amount",
                    SlotType.VECTOR if vector else SlotType.SCALAR,
                    unit or Unit("currency", "USD"),
                    shape=(1,) if vector else (),
                )
            }
        ),
        output_slots=frozenset(),
        parameters=(),
        fidelity=FidelityLevel.LOW,
        complexity=ComplexityClass.O_1,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )


def _selected_registry(tmp_path, *, variant: str = "valid"):
    unit = MoneyUnit(currency="EUR" if variant == "other_currency" else "USD")
    if variant in {"ratio", "percent", "unbound_ratio"}:
        unit = RateUnit(base="percent" if variant == "percent" else "ratio")
    if variant == "label_only":
        unit = GenericUnit(label="USD")
    slot = RegistrySlotSpec(
        slot_id="selected.amount",
        state_path="tax_rate" if variant in {"ratio", "percent"} else None,
        scope=SlotScope.PER_AGENT if variant == "vector_scope" else SlotScope.GLOBAL,
        kind=SlotKind.FLOW if variant == "flow" else SlotKind.STOCK,
        value_type=SlotValueType.INT if variant == "integer" else SlotValueType.DECIMAL,
        unit=None if variant == "no_unit" else UnitRef(unit_id="model_unit"),
        merge_rule={"rule_id": "sum"},
        shape=["N"] if variant == "vector_shape" else None,
    )
    store = FileSystemCAS(tmp_path / "cas")
    bundle = build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots={slot.slot_id: slot}),
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=MechanismTypeRegistry(),
        constraint_registry=ConstraintRegistry(),
        units_registry=(
            None if variant == "no_units" else UnitsRegistry(units={"model_unit": unit})
        ),
        return_selected_profile=True,
    )
    return load_registry_bundle_content(store, bundle.bundle_ref)


def test_registered_ratio_requires_exact_fraction_and_state_source(tmp_path) -> None:
    """A different spelling, scale or rate base cannot silently convert a selected value."""
    signature = _read_only_signature(unit=Units.FRACTION)
    registry = _selected_registry(tmp_path, variant="ratio")
    source = validate_registered_method_input(
        signature,
        input_slot_id="local_amount",
        registered_slot_id="selected.amount",
        registry=registry,
    )
    assert source is registry.slot_registry.slots["selected.amount"]
    writing = replace(
        signature,
        parameters=(ParameterSpec("target_slot", None, is_static=True),),
        patch_targets=(MethodPatchTargetContract("target_slot", "local_amount"),),
    )
    with pytest.raises(ValueError, match="^method_input_abi_unit_mismatch$"):
        validate_registered_method_input(
            writing,
            input_slot_id="local_amount",
            registered_slot_id="selected.amount",
            registry=registry,
        )
    for incompatible in (
        Units.PERCENT,
        Units.USD,
        Unit("rate", "ratio"),
        Unit("ratio", "1", scale=0.01),
    ):
        with pytest.raises(ValueError, match="^method_input_abi_unit_mismatch$"):
            validate_registered_method_input(
                _read_only_signature(unit=incompatible),
                input_slot_id="local_amount",
                registered_slot_id="selected.amount",
                registry=registry,
            )
    for variant in ("percent", "unbound_ratio", "valid"):
        with pytest.raises(ValueError, match="^method_input_abi_unit_mismatch$"):
            validate_registered_method_input(
                signature,
                input_slot_id="local_amount",
                registered_slot_id="selected.amount",
                registry=_selected_registry(tmp_path / variant, variant=variant),
            )


@pytest.mark.parametrize("variant", ["valid", "flow"])
def test_read_only_method_accepts_registered_money_without_patch_targets(tmp_path, variant) -> None:
    signature = _read_only_signature()
    assert signature.patch_targets == ()
    registry = _selected_registry(tmp_path, variant=variant)
    source = validate_registered_method_input(
        signature,
        input_slot_id="local_amount",
        registered_slot_id="selected.amount",
        registry=registry,
    )
    assert source is registry.slot_registry.slots["selected.amount"]
    assert source.unit == UnitRef(unit_id="model_unit")


@pytest.mark.parametrize(
    ("variant", "code"),
    [
        ("vector_scope", "method_input_source_profile_mismatch"),
        ("vector_shape", "method_input_source_profile_mismatch"),
        ("integer", "method_input_source_profile_mismatch"),
        ("other_currency", "method_input_abi_unit_mismatch"),
        ("label_only", "method_input_abi_unit_mismatch"),
        ("no_unit", "method_input_abi_unit_mismatch"),
        ("no_units", "method_input_abi_unit_mismatch"),
    ],
)
def test_registered_input_does_not_infer_scalar_or_currency_from_labels(
    tmp_path, variant, code
) -> None:
    with pytest.raises(ValueError, match=f"^{code}$"):
        validate_registered_method_input(
            _read_only_signature(),
            input_slot_id="local_amount",
            registered_slot_id="selected.amount",
            registry=_selected_registry(tmp_path, variant=variant),
        )


@pytest.mark.parametrize("unit", [Unit("currency", "EUR"), Unit("currency", "USD", scale=0.01)])
def test_registered_input_requires_exact_abi_currency_and_scale(tmp_path, unit) -> None:
    with pytest.raises(ValueError, match="^method_input_abi_unit_mismatch$"):
        validate_registered_method_input(
            _read_only_signature(unit=unit),
            input_slot_id="local_amount",
            registered_slot_id="selected.amount",
            registry=_selected_registry(tmp_path),
        )


def test_registered_input_refuses_missing_local_or_global_identity_and_vector_abi(tmp_path) -> None:
    registry = _selected_registry(tmp_path)
    signature = _read_only_signature()
    for selected_signature, local_id in (
        (signature, "foreign"),
        (_read_only_signature(vector=True), "local_amount"),
        (replace(signature, input_slots=frozenset()), "local_amount"),
    ):
        with pytest.raises(ValueError, match="^method_input_abi_scalar_slot_unavailable$"):
            validate_registered_method_input(
                selected_signature,
                input_slot_id=local_id,
                registered_slot_id="selected.amount",
                registry=registry,
            )
    with pytest.raises(ValueError, match="^method_input_source_unregistered$"):
        validate_registered_method_input(
            signature,
            input_slot_id="local_amount",
            registered_slot_id="foreign.amount",
            registry=registry,
        )


def _selected_amount_vector_registry(tmp_path, *, changes=None, unit=None):
    slot = RegistrySlotSpec(
        slot_id="selected.amount",
        scope=SlotScope.GLOBAL,
        kind=SlotKind.FLOW,
        value_type=SlotValueType.DECIMAL,
        unit=UnitRef(unit_id="model_unit"),
        merge_rule={"rule_id": "sum"},
        shape=["n_obs"],
        dtype="float64",
    )
    if changes:
        slot = slot.model_copy(update=changes)
    store = FileSystemCAS(tmp_path / "cas")
    bundle = build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots={slot.slot_id: slot}),
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=MechanismTypeRegistry(),
        constraint_registry=ConstraintRegistry(),
        units_registry=UnitsRegistry(units={"model_unit": unit or GenericUnit(label="amount")}),
        return_selected_profile=True,
    )
    return load_registry_bundle_content(store, bundle.bundle_ref)


def _amount_vector_signature():
    signature = _read_only_signature()
    return replace(
        signature,
        input_slots=frozenset(
            {SlotSpec("local_amount", SlotType.VECTOR, Unit("value", "amount"), shape=("n_obs",))}
        ),
    )


def test_registered_vector_requires_actual_selected_generic_amount_unit(tmp_path) -> None:
    registry = _selected_amount_vector_registry(tmp_path)
    assert (
        validate_registered_method_input(
            _amount_vector_signature(),
            input_slot_id="local_amount",
            registered_slot_id="selected.amount",
            registry=registry,
        )
        is registry.slot_registry.slots["selected.amount"]
    )


@pytest.mark.parametrize("unit", [MoneyUnit(currency="USD"), GenericUnit(label="USD")])
def test_registered_vector_does_not_coerce_money_or_foreign_generic_unit(tmp_path, unit) -> None:
    with pytest.raises(ValueError, match="^method_input_abi_unit_mismatch$"):
        validate_registered_method_input(
            _amount_vector_signature(),
            input_slot_id="local_amount",
            registered_slot_id="selected.amount",
            registry=_selected_amount_vector_registry(tmp_path, unit=unit),
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"scope": SlotScope.PER_AGENT},
        {"state_path": "agents.income"},
        {"value_type": SlotValueType.INT},
        {"shape": []},
        {"shape": ["foreign"]},
        {"dtype": "int64"},
    ],
)
def test_registered_vector_preserves_explicit_rank_dtype_and_pathless_source(
    tmp_path, changes
) -> None:
    with pytest.raises(ValueError, match="^method_input_vector_source_profile_mismatch$"):
        validate_registered_method_input(
            _amount_vector_signature(),
            input_slot_id="local_amount",
            registered_slot_id="selected.amount",
            registry=_selected_amount_vector_registry(tmp_path, changes=changes),
        )
