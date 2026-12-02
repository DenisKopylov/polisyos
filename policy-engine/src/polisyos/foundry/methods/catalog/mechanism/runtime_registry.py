"""Mechanism runtime descriptors derived from the canonical MethodRegistry."""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Iterator, Mapping
from collections.abc import Mapping as MappingABC
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from polisyos.core.artifacts import SchemaInfo
from polisyos.foundry.contracts.fidelity import FidelityLevel as RuntimeFidelityLevel
from polisyos.foundry.contracts.specs import (
    MECHANISM_SPECS,
    get_mechanism_spec,
    mechanism_catalog,
    validate_mechanism_params,
)
from polisyos.ir import FidelityLevel as IRFidelityLevel
from polisyos.ir.kernel import MechanismTypeSpec

if TYPE_CHECKING:
    from polisyos.foundry.methods.selection.registry import MethodRegistry


_PAYLOAD_SCHEMA_NAME = "polisyos.foundry.LoweredMechanismPayload"
LOWERED_MECHANISM_PAYLOAD_SCHEMA = SchemaInfo(name=_PAYLOAD_SCHEMA_NAME, version="0.3.0")
_LEGACY_PAYLOAD_SCHEMA = SchemaInfo(name=_PAYLOAD_SCHEMA_NAME, version="0.2.0")


class MechanismExecutableBinding(BaseModel):
    """Identify one registry selection and the source of its resolved kernel class."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    method_fqn: str = Field(min_length=1)
    method_abi_digest: str = Field(min_length=1)
    kernel_import_path: str = Field(min_length=1)
    kernel_class_source_hash: str = Field(pattern=r"^[0-9a-f]{32}$")


@dataclass(frozen=True)
class MechanismRuntimeDescriptor:
    """Mechanism runtime descriptor data model."""

    mechanism_type: str
    method_fqn: str
    mechanism_class_path: str
    supported_fidelities: frozenset[RuntimeFidelityLevel]
    hybrid_default: RuntimeFidelityLevel
    method_abi_digest: str = ""

    @property
    def mechanism_class(self) -> type[Any]:
        mechanism_class = _load_symbol(self.mechanism_class_path)
        if not inspect.isclass(mechanism_class):
            raise TypeError(
                "Runtime mechanism descriptor resolved a non-class object for "
                f"'{self.mechanism_type}': {self.mechanism_class_path}"
            )
        return mechanism_class


_ALL_RUNTIME_FIDELITIES = frozenset(RuntimeFidelityLevel)


class _MechanismRegistryView(MappingABC[str, MechanismRuntimeDescriptor]):
    """Compatibility view backed by the unified mechanism method catalog."""

    def _mapping(self) -> dict[str, MechanismRuntimeDescriptor]:
        return {
            key: candidates[0]
            for key, candidates in _runtime_registry_candidates(_method_registry()).items()
            if len(candidates) == 1
        }

    def __getitem__(self, key: str) -> MechanismRuntimeDescriptor:
        return self._mapping()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._mapping())

    def __len__(self) -> int:
        return len(self._mapping())


MECHANISM_REGISTRY: MappingABC[str, MechanismRuntimeDescriptor] = _MechanismRegistryView()


class MissingRuntimeMechanismSupportError(ValueError):
    """Raised when a mechanism exists in IR but has no executable Foundry runtime."""

    def __init__(self, mech_type: str) -> None:
        self.mech_type = str(mech_type)
        available = ", ".join(sorted(MECHANISM_REGISTRY))
        super().__init__(
            "Mechanism is registered in IR but not executable in Foundry runtime: "
            f"'{self.mech_type}'. Available runtime mechanisms: [{available}]"
        )


class UnsupportedRuntimeFidelityError(ValueError):
    """Raised when a runtime mechanism does not support requested fidelity."""

    code = "runtime_mechanism_fidelity_unsupported"

    def __init__(
        self,
        mech_type: str,
        requested: RuntimeFidelityLevel,
        supported: frozenset[RuntimeFidelityLevel],
    ) -> None:
        supported_labels = ", ".join(sorted(item.value for item in supported))
        super().__init__(
            "Unsupported runtime fidelity for mechanism "
            f"'{mech_type}': '{requested.value}' not in [{supported_labels}]"
        )


class RuntimeMechanismSelectionError(ValueError):
    """The available registry cannot establish the requested executable selection."""

    def __init__(self, code: str, selection: str) -> None:
        self.code = code
        super().__init__(f"{code}:{selection}")


def has_runtime_mechanism_support(mech_type: str) -> bool:
    """Return whether the type has any executable registration."""
    return mech_type in _runtime_registry_candidates(_method_registry())


def get_mechanism_descriptor(mech_type: str) -> MechanismRuntimeDescriptor:
    """Resolve an unpinned mechanism only when its type has one registration."""
    candidates = _runtime_registry_candidates(_method_registry()).get(mech_type)
    if not candidates:
        raise MissingRuntimeMechanismSupportError(mech_type)
    if len(candidates) != 1:
        raise RuntimeMechanismSelectionError("runtime_mechanism_unpinned_ambiguous", mech_type)
    return candidates[0]


def get_mechanism_class(mech_type: str) -> type[Any]:
    """Return mechanism class."""
    return get_mechanism_descriptor(mech_type).mechanism_class


def resolve_runtime_fidelity(
    mech_type: str,
    requested_fidelity: IRFidelityLevel | str | None,
    *,
    lowered_payload: Mapping[str, object] | None = None,
    lowered_payload_schema: SchemaInfo | None = None,
) -> RuntimeFidelityLevel:
    """Resolve declared fidelity through the selected executable when available.

    Args:
        mech_type: Runtime type named by the compiled graph.
        requested_fidelity: Fidelity declared by the source model.
        lowered_payload: Optional exact selected mechanism payload.
        lowered_payload_schema: Manifest schema of that selected payload.

    Returns:
        Reconciled runtime fidelity for the selected mechanism.

    Raises:
        ValueError: If the selected payload, executable, or fidelity cannot be reconciled.
    """
    binding = (
        validate_lowered_mechanism_payload_profile(lowered_payload, lowered_payload_schema)
        if lowered_payload is not None
        else None
    )
    if binding is None:
        descriptor = get_mechanism_descriptor(mech_type)
    else:
        descriptor, _ = _resolve_bound_kernel(mech_type, binding)
    fidelity = _resolve_descriptor_fidelity(descriptor, requested_fidelity)
    if lowered_payload is not None and lowered_payload.get("selected_fidelity") != fidelity.value:
        raise RuntimeMechanismSelectionError("runtime_mechanism_binding_fidelity_drift", mech_type)
    return fidelity


def select_mechanism_executable_binding(
    mech_type: str, requested_fidelity: IRFidelityLevel | str | None
) -> tuple[MechanismExecutableBinding, RuntimeFidelityLevel]:
    """Pin a new compilation to the latest version of its one registered lineage."""
    from polisyos.foundry.methods.selection.resolution import ResolutionPolicy

    registry = _method_registry()
    candidates = _runtime_registry_candidates(registry).get(mech_type)
    if not candidates:
        raise MissingRuntimeMechanismSupportError(mech_type)
    base_fqns = {candidate.method_fqn.rsplit("@", 1)[0] for candidate in candidates}
    if len(base_fqns) != 1:
        raise RuntimeMechanismSelectionError("runtime_mechanism_lineage_ambiguous", mech_type)
    if len(candidates) == 1:
        descriptor = candidates[0]
    else:
        selected = registry.get(next(iter(base_fqns)), policy=ResolutionPolicy.LATEST)
        descriptor = _descriptor_for_fqn(registry, mech_type, selected.signature.fqn)
    fidelity = _resolve_descriptor_fidelity(descriptor, requested_fidelity)
    return _binding_for_descriptor(descriptor, _selected_kernel_class(descriptor)), fidelity


def read_mechanism_executable_binding(
    payload: Mapping[str, object],
) -> MechanismExecutableBinding | None:
    """Decode the selected executable, preserving the legacy unpinned form."""
    if "executable_binding" not in payload:
        return None
    if payload.get("selected_fidelity") not in tuple(item.value for item in RuntimeFidelityLevel):
        raise RuntimeMechanismSelectionError(
            "runtime_mechanism_binding_fidelity_missing", str(payload.get("mechanism_id", ""))
        )
    try:
        return MechanismExecutableBinding.model_validate(payload["executable_binding"])
    except ValidationError as exc:
        raise RuntimeMechanismSelectionError(
            "runtime_mechanism_binding_invalid", str(payload.get("mechanism_id", ""))
        ) from exc


def validate_lowered_mechanism_payload_profile(
    payload: Mapping[str, object], schema: SchemaInfo | None
) -> MechanismExecutableBinding | None:
    """Require the executable binding for the pinned lowered payload codec."""
    has_binding = "executable_binding" in payload
    if schema not in (LOWERED_MECHANISM_PAYLOAD_SCHEMA, _LEGACY_PAYLOAD_SCHEMA) or has_binding != (
        schema == LOWERED_MECHANISM_PAYLOAD_SCHEMA
    ):
        raise RuntimeMechanismSelectionError(
            "runtime_mechanism_payload_profile_mismatch", str(payload.get("mechanism_id", ""))
        )
    return read_mechanism_executable_binding(payload)


def _resolve_descriptor_fidelity(
    descriptor: MechanismRuntimeDescriptor, requested_fidelity: IRFidelityLevel | str | None
) -> RuntimeFidelityLevel:
    requested = (
        requested_fidelity
        if isinstance(requested_fidelity, IRFidelityLevel)
        else IRFidelityLevel(requested_fidelity or IRFidelityLevel.HYBRID.value)
    )

    if requested == IRFidelityLevel.SURROGATE_FLUID:
        resolved = RuntimeFidelityLevel.SURROGATE_FLUID
    elif requested == IRFidelityLevel.SURROGATE_DISCRETE:
        resolved = RuntimeFidelityLevel.RELAXED_DISCRETE
    elif requested == IRFidelityLevel.FULL_DISCRETE:
        resolved = RuntimeFidelityLevel.HARD_DISCRETE
    else:
        resolved = descriptor.hybrid_default

    return _require_supported_fidelity(descriptor, resolved)


def _require_supported_fidelity(
    descriptor: MechanismRuntimeDescriptor, resolved: RuntimeFidelityLevel
) -> RuntimeFidelityLevel:
    if resolved not in descriptor.supported_fidelities:
        raise UnsupportedRuntimeFidelityError(
            descriptor.mechanism_type,
            requested=resolved,
            supported=descriptor.supported_fidelities,
        )
    return resolved


def _init_kwargs(mech_cls: type[Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    signature = inspect.signature(mech_cls.__init__)
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in signature.parameters.values()):
        return kwargs
    accepted = {}
    for name in signature.parameters:
        if name == "self":
            continue
        if name in kwargs:
            accepted[name] = kwargs[name]
    return accepted


def create_mechanism(
    intervention: Any,
    n_agents: int,
    n_firms: int = 0,
    *,
    selected_fidelity: RuntimeFidelityLevel | str | None = None,
) -> Any:
    """Create mechanism."""
    mechanism_type, params = _extract_intervention_fields(intervention)
    validate_mechanism_params(mechanism_type, params)
    descriptor = get_mechanism_descriptor(mechanism_type)
    runtime_fidelity = _require_supported_fidelity(
        descriptor, _coerce_runtime_fidelity(selected_fidelity) or descriptor.hybrid_default
    )
    mech_cls = descriptor.mechanism_class
    init_kwargs = {
        "n_agents": n_agents,
        "n_firms": n_firms,
        "fidelity": runtime_fidelity,
        **params,
    }
    return mech_cls(**_init_kwargs(mech_cls, init_kwargs))


def create_mechanism_from_spec(
    mechanism_type: str,
    params: dict[str, Any],
    n_agents: int,
    n_firms: int = 0,
    *,
    mechanism_spec: MechanismTypeSpec | None = None,
    selected_fidelity: RuntimeFidelityLevel | str | None = None,
    executable_binding: MechanismExecutableBinding | None = None,
) -> Any:
    """Construct a mechanism from validated parameters and its selected executable."""
    coerced = _coerce_params(params)
    validate_mechanism_params(mechanism_type, coerced, mechanism_spec=mechanism_spec)
    if executable_binding is None:
        descriptor = get_mechanism_descriptor(mechanism_type)
        mech_cls = descriptor.mechanism_class
    else:
        descriptor, mech_cls = _resolve_bound_kernel(mechanism_type, executable_binding)
    runtime_fidelity = _require_supported_fidelity(
        descriptor, _coerce_runtime_fidelity(selected_fidelity) or descriptor.hybrid_default
    )
    init_kwargs = {
        "n_agents": n_agents,
        "n_firms": n_firms,
        "fidelity": runtime_fidelity,
        **coerced,
    }
    if executable_binding is not None and "fidelity" in coerced:
        supplied_fidelity = _coerce_runtime_fidelity(coerced["fidelity"])
        if selected_fidelity is not None and supplied_fidelity not in (None, runtime_fidelity):
            raise RuntimeMechanismSelectionError(
                "runtime_mechanism_binding_fidelity_conflict", descriptor.method_fqn
            )
        init_kwargs["fidelity"] = _require_supported_fidelity(
            descriptor, supplied_fidelity or runtime_fidelity
        )
    return mech_cls(**_init_kwargs(mech_cls, init_kwargs))


def _coerce_runtime_fidelity(
    value: RuntimeFidelityLevel | str | None,
) -> RuntimeFidelityLevel | None:
    if value is None:
        return None
    if isinstance(value, RuntimeFidelityLevel):
        return value
    return RuntimeFidelityLevel(str(value))


def _coerce_params(value: Any) -> Any:
    from decimal import Decimal, InvalidOperation

    from polisyos.ir.kernel import CountValue, DurationValue, MoneyValue, RateValue

    if isinstance(value, RateValue):
        return float(value.as_ratio())
    if isinstance(value, MoneyValue):
        return float(value.amount)
    if isinstance(value, CountValue):
        return float(value.value)
    if isinstance(value, DurationValue):
        return float(value.value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, str):
        try:
            return float(Decimal(value))
        except InvalidOperation:
            return value
    if isinstance(value, list):
        return [_coerce_params(item) for item in value]
    if isinstance(value, dict):
        return {key: _coerce_params(val) for key, val in value.items()}
    return value


def _extract_intervention_fields(intervention: Any) -> tuple[str, dict[str, Any]]:
    if isinstance(intervention, Mapping):
        mechanism_type = intervention.get("mechanism_type") or intervention.get("kind")
        params = intervention.get("parameters") or intervention.get("params") or {}
    else:
        mechanism_type = getattr(intervention, "mechanism_type", None) or getattr(
            intervention, "kind", None
        )
        params = (
            getattr(intervention, "parameters", None) or getattr(intervention, "params", None) or {}
        )
    if not mechanism_type:
        raise ValueError("Intervention missing mechanism_type/kind")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("Intervention params must be a dict")
    return mechanism_type, params


def _method_registry() -> MethodRegistry:
    from polisyos.foundry.methods.catalog.mechanism import (
        ensure_mechanism_methods_registered,
    )
    from polisyos.foundry.methods.selection.registry import get_registry

    registry = get_registry()
    ensure_mechanism_methods_registered(registry)
    return registry


def _runtime_registry_candidates(
    registry: MethodRegistry,
) -> dict[str, list[MechanismRuntimeDescriptor]]:
    from polisyos.foundry.methods.base import MethodKind

    descriptors: dict[str, list[MechanismRuntimeDescriptor]] = {}
    for signature in registry.list_all():
        if signature.kind is MethodKind.MECHANISM:
            descriptor = _runtime_descriptor(registry.get(signature.fqn))
            if descriptor is not None:
                descriptors.setdefault(descriptor.mechanism_type, []).append(descriptor)
    return {key: descriptors[key] for key in sorted(descriptors)}


def _descriptor_for_fqn(
    registry: MethodRegistry, mech_type: str, method_fqn: str
) -> MechanismRuntimeDescriptor:
    from polisyos.foundry.methods.base import MethodKind
    from polisyos.foundry.methods.exceptions import MethodNotFoundError

    signature = registry.get_signature(method_fqn)
    if signature is None or signature.kind is not MethodKind.MECHANISM:
        raise RuntimeMechanismSelectionError("runtime_mechanism_binding_unavailable", method_fqn)
    try:
        descriptor = _runtime_descriptor(registry.get(method_fqn))
    except MethodNotFoundError as exc:
        raise RuntimeMechanismSelectionError(
            "runtime_mechanism_binding_unavailable", method_fqn
        ) from exc
    if (
        descriptor is None
        or descriptor.method_fqn != method_fqn
        or descriptor.mechanism_type != mech_type
    ):
        raise RuntimeMechanismSelectionError("runtime_mechanism_binding_drift", method_fqn)
    return descriptor


def _runtime_descriptor(method_class: Any) -> MechanismRuntimeDescriptor | None:
    mechanism_type = str(getattr(method_class, "runtime_mechanism_type", "")).strip()
    mechanism_class_path = str(getattr(method_class, "runtime_mechanism_class_path", "")).strip()
    if not mechanism_type or not mechanism_class_path:
        return None
    return MechanismRuntimeDescriptor(
        mechanism_type=mechanism_type,
        method_fqn=method_class.signature.fqn,
        mechanism_class_path=mechanism_class_path,
        supported_fidelities=_coerce_supported_fidelities(
            getattr(method_class, "supported_runtime_fidelities", _ALL_RUNTIME_FIDELITIES)
        ),
        hybrid_default=_coerce_runtime_fidelity_value(
            getattr(
                method_class,
                "hybrid_default_runtime_fidelity",
                RuntimeFidelityLevel.SURROGATE_FLUID,
            )
        ),
        method_abi_digest=method_class.signature.abi_digest(),
    )


def _binding_for_descriptor(
    descriptor: MechanismRuntimeDescriptor, mechanism_class: type[Any]
) -> MechanismExecutableBinding:
    from polisyos.foundry.methods.artifacts import compute_source_hash

    source_hash = compute_source_hash(mechanism_class, fallback_value="")
    if not source_hash:
        raise RuntimeMechanismSelectionError(
            "runtime_mechanism_kernel_source_unavailable", descriptor.method_fqn
        )
    return MechanismExecutableBinding(
        method_fqn=descriptor.method_fqn,
        method_abi_digest=descriptor.method_abi_digest,
        kernel_import_path=descriptor.mechanism_class_path,
        kernel_class_source_hash=source_hash,
    )


def _selected_kernel_class(descriptor: MechanismRuntimeDescriptor) -> type[Any]:
    try:
        return descriptor.mechanism_class
    except (AttributeError, ImportError, TypeError, ValueError) as exc:
        raise RuntimeMechanismSelectionError(
            "runtime_mechanism_kernel_unavailable", descriptor.method_fqn
        ) from exc


def _resolve_bound_kernel(
    mech_type: str, binding: MechanismExecutableBinding
) -> tuple[MechanismRuntimeDescriptor, type[Any]]:
    descriptor = _descriptor_for_fqn(_method_registry(), mech_type, binding.method_fqn)
    kernel = _selected_kernel_class(descriptor)
    if _binding_for_descriptor(descriptor, kernel) != binding:
        raise RuntimeMechanismSelectionError("runtime_mechanism_binding_drift", binding.method_fqn)
    return descriptor, kernel


def _coerce_supported_fidelities(values: Any) -> frozenset[RuntimeFidelityLevel]:
    if isinstance(values, RuntimeFidelityLevel):
        return frozenset({values})
    if isinstance(values, str):
        return frozenset({RuntimeFidelityLevel(str(values))})
    try:
        return frozenset(_coerce_runtime_fidelity_value(item) for item in values)
    except TypeError:
        return _ALL_RUNTIME_FIDELITIES


def _coerce_runtime_fidelity_value(value: Any) -> RuntimeFidelityLevel:
    if isinstance(value, RuntimeFidelityLevel):
        return value
    return RuntimeFidelityLevel(str(value))


def _load_symbol(path: str) -> Any:
    module_name, separator, symbol_name = str(path).partition(":")
    if not separator or not module_name or not symbol_name:
        raise ValueError(f"Invalid symbol path: {path!r}")
    module = importlib.import_module(module_name)
    return getattr(module, symbol_name)


__all__ = [
    "MECHANISM_REGISTRY",
    "MECHANISM_SPECS",
    "MechanismRuntimeDescriptor",
    "MissingRuntimeMechanismSupportError",
    "UnsupportedRuntimeFidelityError",
    "create_mechanism",
    "create_mechanism_from_spec",
    "get_mechanism_class",
    "get_mechanism_descriptor",
    "get_mechanism_spec",
    "has_runtime_mechanism_support",
    "mechanism_catalog",
    "resolve_runtime_fidelity",
    "validate_mechanism_params",
]
