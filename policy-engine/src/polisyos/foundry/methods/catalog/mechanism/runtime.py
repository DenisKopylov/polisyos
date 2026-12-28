"""Public mechanism runtime module API."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

import numpy as np

from polisyos.core.observability import DeterminismTier
from polisyos.foundry.contracts.fidelity import FidelityLevel as RuntimeFidelityLevel
from polisyos.foundry.methods.base import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodKind,
    MethodMetadata,
    MethodSignature,
    ParameterSpec,
    SideEffectProfile,
    SlotSpec,
    SlotType,
    Unit,
    foundry_method,
)

RUNTIME_MECHANISM_METHOD_AUTHORITY_SCOPE: dict[str, tuple[str, ...] | str] = {
    "method_family": "mechanism_runtime_execution",
    "satisfies_method_obligations": (),
    "not_sufficient_for_method_obligations": (
        "analytical_proof_surfaces",
        "assumptions",
        "causal_effect_estimation",
        "distributional_evidence",
        "heterogeneity_by_region_or_firm_size",
        "implementation_feasibility",
        "limitations",
        "missingness_diagnostics",
        "objective_tradeoff_evidence",
        "sensitivity_or_transportability_diagnostic",
        "uncertainty_interval",
    ),
}
_RUNTIME_METHOD_FAMILY = str(RUNTIME_MECHANISM_METHOD_AUTHORITY_SCOPE["method_family"])
_RUNTIME_METHOD_NOT_SUFFICIENT_FOR = tuple(
    str(item)
    for item in RUNTIME_MECHANISM_METHOD_AUTHORITY_SCOPE["not_sufficient_for_method_obligations"]
)


def _result_slot() -> frozenset[SlotSpec]:
    return frozenset({SlotSpec("result", SlotType.SCALAR, Unit("result", "json"))})


def _serialize_tree(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _serialize_tree(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_tree(item) for item in value]
    if hasattr(value, "shape") and hasattr(value, "dtype"):
        arr = np.asarray(value)
        if arr.shape == ():
            scalar = arr.item()
            if isinstance(scalar, np.generic):
                return scalar.item()
            return scalar
        return arr.tolist()
    if isinstance(value, np.generic):
        return value.item()
    return value


def _coerce_target_mask(value: Any) -> Any:
    if value is None:
        return None
    import jax.numpy as jnp

    return jnp.asarray(value, dtype=jnp.bool_)


def _population_shape(state: Any) -> tuple[int, int]:
    n_agents = 0
    n_firms = 0
    agents = getattr(state, "agents", None)
    firms = getattr(state, "firms", None)
    if agents is not None and hasattr(agents, "size"):
        n_agents = int(agents.size)
    if firms is not None and hasattr(firms, "size"):
        n_firms = int(firms.size)
    return n_agents, n_firms


def _coerce_runtime_state(value: Any, *, allow_queue: bool = False) -> Any:
    if hasattr(value, "agents") or hasattr(value, "firms"):
        return value
    if allow_queue and isinstance(value, Mapping) and "queue_length" in value:
        import jax.numpy as jnp

        from polisyos.foundry.execute.queue import QueueState

        return QueueState(queue_length=jnp.asarray(value["queue_length"], dtype=jnp.float32))
    raise TypeError("mechanism runtime methods require a Foundry runtime state object")


def _runtime_fidelity(params: Mapping[str, Any]) -> Any:
    from polisyos.foundry.contracts.fidelity import FidelityLevel as RuntimeFidelityLevel

    return RuntimeFidelityLevel(
        str(params.get("fidelity", RuntimeFidelityLevel.SURROGATE_FLUID.value))
    )


def _apply_runtime_mechanism(
    mechanism_type: str,
    state: Any,
    params: Mapping[str, Any],
    *,
    allow_queue: bool = False,
    param_keys: tuple[str, ...],
) -> dict[str, Any]:
    runtime_state = _coerce_runtime_state(state, allow_queue=allow_queue)
    fidelity = _runtime_fidelity(params)
    n_agents, n_firms = _population_shape(runtime_state)
    mechanism_params = {key: params.get(key) for key in param_keys if key in params}
    import jax

    from polisyos.foundry.methods.catalog.mechanism.runtime_registry import (
        create_mechanism_from_spec,
    )

    mechanism = create_mechanism_from_spec(
        mechanism_type,
        mechanism_params,
        n_agents=n_agents,
        n_firms=n_firms,
        selected_fidelity=fidelity,
    )
    if hasattr(mechanism, "debug_mode"):
        # equinox modules are frozen dataclasses; debug_mode is a Python bool
        # (static field), so eqx.tree_at doesn't apply.  We bypass the frozen
        # guard via object.__setattr__, which is the standard equinox pattern
        # for mutating static fields outside of __init__.
        object.__setattr__(mechanism, "debug_mode", bool(params.get("debug_mode", False)))
    key = jax.random.PRNGKey(int(params.get("__seed__", 0)))
    initialized_state, key = mechanism.init_state(runtime_state, key)
    patches, _ = mechanism.emit_patches(
        initialized_state,
        key,
        target_mask=_coerce_target_mask(params.get("target_mask")),
    )
    return {
        "result": {
            "mechanism_type": mechanism_type,
            "runtime_fidelity": fidelity.value,
            "patches": _serialize_tree(patches),
            "n_patch_slots": len(patches),
        }
    }


@foundry_method(
    namespace="mechanism.runtime",
    version="1.0.0",
    tags={"mechanism", "runtime", "fiscal", "subsidy", "structural"},
)
class TaxSubsidyMechanismMethod:
    """Tax subsidy mechanism method public type."""

    method_kind: ClassVar[MethodKind] = MethodKind.MECHANISM
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STRICT_CPU
    runtime_stack: ClassVar[tuple[str, ...]] = ("jax",)
    side_effect_profile: ClassVar[SideEffectProfile] = SideEffectProfile.PATCH_EMISSION
    method_authority_family: ClassVar[str] = _RUNTIME_METHOD_FAMILY
    satisfies_method_obligations: ClassVar[tuple[str, ...]] = ()
    not_sufficient_for_method_obligations: ClassVar[tuple[str, ...]] = (
        _RUNTIME_METHOD_NOT_SUFFICIENT_FOR
    )
    runtime_mechanism_type: ClassVar[str] = "tax_subsidy"
    runtime_mechanism_class_path: ClassVar[str] = "polisyos.foundry.execute.mechanisms:TaxSubsidy"
    supported_runtime_fidelities: ClassVar[tuple[RuntimeFidelityLevel, ...]] = tuple(
        RuntimeFidelityLevel
    )
    hybrid_default_runtime_fidelity: ClassVar[RuntimeFidelityLevel] = (
        RuntimeFidelityLevel.SURROGATE_FLUID
    )

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="tax_subsidy",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {SlotSpec("runtime_state", SlotType.SCALAR, Unit("state", "object"))}
        ),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(name="rate", default=0.1),
            ParameterSpec(name="fidelity", default="fluid"),
            ParameterSpec(name="debug_mode", default=False),
            ParameterSpec(name="target_mask", default=None),
        ),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Emit a conditional linear income-subsidy baseline through MethodRegistry.",
        tags=frozenset({"mechanism", "runtime", "fiscal", "subsidy", "structural"}),
        equations={
            "agent_income_delta": "rate * income * sector_weights on active & target",
            "government_balance_delta": "-sum(agent_income_delta)",
        },
        assumptions={
            "empirical_status": "not_established",
            "units_and_clock": "Supplied income units per kernel call; no calendar conversion.",
            "population": "Active agents intersected with the optional target mask.",
        },
        when_to_use="Calculate conditional linear transfers on the supplied simulation state.",
        when_not_to_use="Execution alone does not establish empirical incidence or welfare effects.",
        citations=(
            "Mirrlees, J. (1971). An Exploration in the Theory of Optimum Income Taxation. Review of Economic Studies, 38(2), 175-208.",
        ),
        output_interpretation="Agent income deltas and the opposite government counteraccount; fiscal key unchanged. Signed income retains the supplied mathematical transfer law. No wealth update or automatic welfare evidence.",
    )

    @staticmethod
    def pure_step(state: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        return _apply_runtime_mechanism("tax_subsidy", state, params, param_keys=("rate",))


@foundry_method(
    namespace="mechanism.runtime",
    version="1.0.0",
    tags={"mechanism", "runtime", "fiscal", "tax", "structural"},
)
class IncomeTaxMechanismMethod:
    """Income tax mechanism method public type."""

    method_kind: ClassVar[MethodKind] = MethodKind.MECHANISM
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STRICT_CPU
    runtime_stack: ClassVar[tuple[str, ...]] = ("jax",)
    side_effect_profile: ClassVar[SideEffectProfile] = SideEffectProfile.PATCH_EMISSION
    method_authority_family: ClassVar[str] = _RUNTIME_METHOD_FAMILY
    satisfies_method_obligations: ClassVar[tuple[str, ...]] = ()
    not_sufficient_for_method_obligations: ClassVar[tuple[str, ...]] = (
        _RUNTIME_METHOD_NOT_SUFFICIENT_FOR
    )
    runtime_mechanism_type: ClassVar[str] = "income_tax"
    runtime_mechanism_class_path: ClassVar[str] = "polisyos.foundry.execute.mechanisms:IncomeTax"
    supported_runtime_fidelities: ClassVar[tuple[RuntimeFidelityLevel, ...]] = tuple(
        RuntimeFidelityLevel
    )
    hybrid_default_runtime_fidelity: ClassVar[RuntimeFidelityLevel] = (
        RuntimeFidelityLevel.SURROGATE_FLUID
    )

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="income_tax",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {SlotSpec("runtime_state", SlotType.SCALAR, Unit("state", "object"))}
        ),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(name="rate", default=0.2),
            ParameterSpec(name="fidelity", default="fluid"),
            ParameterSpec(name="debug_mode", default=False),
            ParameterSpec(name="target_mask", default=None),
        ),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Emit a conditional linear reported-income tax baseline through MethodRegistry.",
        tags=frozenset({"mechanism", "runtime", "fiscal", "tax", "structural"}),
        equations={
            "agent_income_delta": "-rate * reported_income on active & target",
            "government_balance_delta": "-sum(agent_income_delta)",
        },
        assumptions={
            "empirical_status": "not_established",
            "units_and_clock": "Supplied income units per kernel call; no calendar conversion.",
            "tax_base": "Reported income, including signed reverse transfers; no clamp to zero.",
            "population": "Active agents intersected with the optional target mask.",
        },
        when_to_use="Calculate conditional linear taxes on the supplied reported-income state.",
        when_not_to_use="Execution alone does not establish causal behavioral responses, calibration or policy authority.",
        citations=(
            "Mirrlees, J. (1971). An Exploration in the Theory of Optimum Income Taxation. Review of Economic Studies, 38(2), 175-208.",
        ),
        output_interpretation="Income deltas and the opposite government counteraccount; fiscal key unchanged. Negative reported income reverses the transfer under this baseline. Distributional, causal and welfare claims require separate evidence.",
    )

    @staticmethod
    def pure_step(state: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        return _apply_runtime_mechanism("income_tax", state, params, param_keys=("rate",))


@foundry_method(
    namespace="mechanism.runtime",
    version="1.0.0",
    tags={"mechanism", "runtime", "labor", "structural"},
)
class LaborMarketMechanismMethod:
    """Labor market mechanism method public type."""

    method_kind: ClassVar[MethodKind] = MethodKind.MECHANISM
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STATISTICAL
    runtime_stack: ClassVar[tuple[str, ...]] = ("jax",)
    side_effect_profile: ClassVar[SideEffectProfile] = SideEffectProfile.PATCH_EMISSION
    method_authority_family: ClassVar[str] = _RUNTIME_METHOD_FAMILY
    satisfies_method_obligations: ClassVar[tuple[str, ...]] = ()
    not_sufficient_for_method_obligations: ClassVar[tuple[str, ...]] = (
        _RUNTIME_METHOD_NOT_SUFFICIENT_FOR
    )
    runtime_mechanism_type: ClassVar[str] = "labor_market"
    runtime_mechanism_class_path: ClassVar[str] = (
        "polisyos.foundry.execute.mechanisms:LaborMarketMechanism"
    )
    supported_runtime_fidelities: ClassVar[tuple[RuntimeFidelityLevel, ...]] = (
        RuntimeFidelityLevel.SURROGATE_FLUID,
        RuntimeFidelityLevel.RELAXED_DISCRETE,
    )
    hybrid_default_runtime_fidelity: ClassVar[RuntimeFidelityLevel] = (
        RuntimeFidelityLevel.SURROGATE_FLUID
    )

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="labor_market",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {SlotSpec("runtime_state", SlotType.SCALAR, Unit("state", "object"))}
        ),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(name="employment_threshold", default=0.5),
            ParameterSpec(name="fidelity", default="fluid"),
            ParameterSpec(name="debug_mode", default=False),
            ParameterSpec(name="target_mask", default=None),
        ),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Emit a conditional threshold-employment baseline through MethodRegistry.",
        tags=frozenset({"mechanism", "runtime", "labor", "structural"}),
        equations={
            "employment": "uniform_draw < employment_threshold",
            "employer": "uniform firm assignment for newly employed agents",
            "income": "firm wage_offer * agent skill_level, or zero when not employed",
        },
        assumptions={
            "empirical_status": "not_established",
            "units_and_clock": "Supplied wage and income units per kernel call; no calendar conversion.",
            "population": "Only active & target agents change; active firm labor counts recompute.",
            "firm_supply": "At least one firm; no search-equilibrium or calibrated matching law.",
        },
        when_to_use="Calculate conditional employment resampling with the declared threshold and supplied firm wages.",
        when_not_to_use="This baseline alone does not establish labor-market calibration, causal policy response or welfare effects.",
        citations=(
            "Diamond, P. (1982). Aggregate Demand Management in Search Equilibrium. Journal of Political Economy, 90(5), 881-894.",
        ),
        output_interpretation="Employment, employer ID, income and active firm-count patches. Employment is resampled, employers are uniform draws and income is wage_offer times skill. Returns the third split key; this is not a universal market or empirical policy effect.",
    )

    @staticmethod
    def pure_step(state: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        return _apply_runtime_mechanism(
            "labor_market",
            state,
            params,
            param_keys=("employment_threshold",),
        )


@foundry_method(
    namespace="mechanism.runtime",
    version="1.0.0",
    tags={"mechanism", "runtime", "candidate", "registered-slot"},
)
class RegisteredAgentBooleanSlotSetMethod:
    """Emit a candidate-only Boolean assignment to selected registered agents."""

    method_kind: ClassVar[MethodKind] = MethodKind.MECHANISM
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STRICT_CPU
    runtime_stack: ClassVar[tuple[str, ...]] = ("jax",)
    side_effect_profile: ClassVar[SideEffectProfile] = SideEffectProfile.PATCH_EMISSION
    method_authority_family: ClassVar[str] = _RUNTIME_METHOD_FAMILY
    satisfies_method_obligations: ClassVar[tuple[str, ...]] = ()
    not_sufficient_for_method_obligations: ClassVar[tuple[str, ...]] = (
        _RUNTIME_METHOD_NOT_SUFFICIENT_FOR
    )
    runtime_mechanism_type: ClassVar[str] = "registered_agent_slot_set"
    runtime_mechanism_class_path: ClassVar[str] = (
        "polisyos.foundry.execute.mechanisms:RegisteredAgentBooleanSlotSetMechanism"
    )
    supported_runtime_fidelities: ClassVar[tuple[RuntimeFidelityLevel, ...]] = (
        RuntimeFidelityLevel.SURROGATE_FLUID,
    )
    hybrid_default_runtime_fidelity: ClassVar[RuntimeFidelityLevel] = (
        RuntimeFidelityLevel.SURROGATE_FLUID
    )

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="registered_agent_slot_set",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {SlotSpec("runtime_state", SlotType.SCALAR, Unit("state", "object"))}
        ),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(name="slot_id", default="", is_static=True),
            ParameterSpec(name="value", default=False, is_static=True),
            ParameterSpec(name="target_mask", default=None, is_static=True),
        ),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N,
        backend=ComputeBackend.JAX,
        kind=MethodKind.MECHANISM,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description=(
            "Emit a selected per-agent Boolean state patch through the registered slot writer."
        ),
        tags=frozenset({"mechanism", "runtime", "candidate", "registered-slot"}),
        equations={"slot_value_i": "assigned_value when target_mask_i else prior_slot_value_i"},
        assumptions={
            "scope": "The selected SlotSpec must be a registered per-agent Boolean slot.",
            "presence": "The patch consumer preserves presence for unselected agents.",
            "authority": "A candidate state patch does not establish an observed event or effect.",
        },
        when_to_use=(
            "Apply an explicit Boolean candidate assignment to selected registered agents."
        ),
        when_not_to_use=(
            "Do not use this patch as evidence that a real service or institutional event occurred."
        ),
        output_interpretation=(
            "Returns a slot value and exact target mask for the state patch consumer; it makes no "
            "event, causal-effect, or authority claim."
        ),
    )

    @staticmethod
    def pure_step(state: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        """Emit the real mechanism patch through the selected runtime class."""
        return _apply_runtime_mechanism(
            "registered_agent_slot_set",
            state,
            params,
            param_keys=("slot_id", "value"),
        )


@foundry_method(
    namespace="mechanism.runtime",
    version="1.0.0",
    tags={"mechanism", "runtime", "queue", "structural"},
)
class QueueMechanismMethod:
    """Queue mechanism method public type."""

    method_kind: ClassVar[MethodKind] = MethodKind.MECHANISM
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STATISTICAL
    runtime_stack: ClassVar[tuple[str, ...]] = ("jax",)
    side_effect_profile: ClassVar[SideEffectProfile] = SideEffectProfile.PATCH_EMISSION
    method_authority_family: ClassVar[str] = _RUNTIME_METHOD_FAMILY
    satisfies_method_obligations: ClassVar[tuple[str, ...]] = ()
    not_sufficient_for_method_obligations: ClassVar[tuple[str, ...]] = (
        _RUNTIME_METHOD_NOT_SUFFICIENT_FOR
    )
    runtime_mechanism_type: ClassVar[str] = "queue"
    runtime_mechanism_class_path: ClassVar[str] = "polisyos.foundry.execute.queue:QueueMechanism"
    supported_runtime_fidelities: ClassVar[tuple[RuntimeFidelityLevel, ...]] = (
        RuntimeFidelityLevel.SURROGATE_FLUID,
        RuntimeFidelityLevel.RELAXED_DISCRETE,
    )
    hybrid_default_runtime_fidelity: ClassVar[RuntimeFidelityLevel] = (
        RuntimeFidelityLevel.SURROGATE_FLUID
    )

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="queue",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {SlotSpec("runtime_state", SlotType.SCALAR, Unit("state", "object"))}
        ),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(name="service_rate", default=1.0),
            ParameterSpec(name="arrival_rate", default=0.5),
            ParameterSpec(name="capacity", default=None),
            ParameterSpec(name="temperature", default=1.0),
            ParameterSpec(name="fidelity", default="fluid"),
            ParameterSpec(name="debug_mode", default=False),
        ),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Emit queue-length patches through the unified MethodRegistry.",
        tags=frozenset({"mechanism", "runtime", "queue", "structural"}),
        when_to_use="Model service congestion in simulation; analyze capacity, waiting times, and throughput under policy changes",
        citations=("Gross, D. & Shortle, J. (2008). Fundamentals of Queueing Theory. Wiley.",),
        output_interpretation="Queue-length patch. Stable queue = lambda < mu (rho < 1). Policy target: reduce waiting time or increase throughput.",
    )

    @staticmethod
    def pure_step(state: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        return _apply_runtime_mechanism(
            "queue",
            state,
            params,
            allow_queue=True,
            param_keys=("service_rate", "arrival_rate", "capacity", "temperature"),
        )


@foundry_method(
    namespace="mechanism.runtime",
    version="1.0.0",
    tags={"mechanism", "runtime", "adaptive-agent", "structural"},
)
class AdaptiveAgentMechanismMethod:
    """Adaptive agent mechanism method public type."""

    method_kind: ClassVar[MethodKind] = MethodKind.MECHANISM
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STATISTICAL
    runtime_stack: ClassVar[tuple[str, ...]] = ("jax", "equinox", "optax")
    side_effect_profile: ClassVar[SideEffectProfile] = SideEffectProfile.PATCH_EMISSION
    method_authority_family: ClassVar[str] = _RUNTIME_METHOD_FAMILY
    satisfies_method_obligations: ClassVar[tuple[str, ...]] = ()
    not_sufficient_for_method_obligations: ClassVar[tuple[str, ...]] = (
        _RUNTIME_METHOD_NOT_SUFFICIENT_FOR
    )
    runtime_mechanism_type: ClassVar[str] = "adaptive_agent"
    runtime_mechanism_class_path: ClassVar[str] = (
        "polisyos.foundry.agent_sim.agents:AdaptiveAgentMechanism"
    )
    supported_runtime_fidelities: ClassVar[tuple[RuntimeFidelityLevel, ...]] = tuple(
        RuntimeFidelityLevel
    )
    hybrid_default_runtime_fidelity: ClassVar[RuntimeFidelityLevel] = (
        RuntimeFidelityLevel.SURROGATE_FLUID
    )

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="adaptive_agent",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {SlotSpec("runtime_state", SlotType.SCALAR, Unit("state", "object"))}
        ),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(name="observation_space", default=("agents.income",), is_static=True),
            ParameterSpec(
                name="action_space",
                default={"type": "continuous", "affects": ["agents.income"]},
                is_static=True,
            ),
            ParameterSpec(name="utility", default=None, is_static=True),
            ParameterSpec(name="policy_model", default=None, is_static=True),
            ParameterSpec(name="weights_artifact", default=None, is_static=True),
            ParameterSpec(name="learning_rate", default=0.01),
            ParameterSpec(name="seed", default=0, is_static=True),
            ParameterSpec(name="stochastic", default=True, is_static=True),
            ParameterSpec(name="fidelity", default="fluid"),
            ParameterSpec(name="debug_mode", default=False),
            ParameterSpec(name="target_mask", default=None),
        ),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Emit adaptive agent policy patches through the unified MethodRegistry.",
        tags=frozenset({"mechanism", "runtime", "adaptive-agent", "structural"}),
        when_to_use="Endogenous agent decision-making with learning; model behavioral responses to policy interventions",
        citations=(
            "Tesfatsion, L. (2006). Agent-Based Computational Economics: A Constructive Approach to Economic Theory. Handbook of Computational Economics, Vol. 2.",
        ),
        output_interpretation="Policy patches reflecting agent decisions. Track policy convergence over steps. Evaluate welfare under learned vs fixed policy.",
    )

    @staticmethod
    def pure_step(state: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        return _apply_runtime_mechanism(
            "adaptive_agent",
            state,
            params,
            param_keys=(
                "observation_space",
                "action_space",
                "utility",
                "policy_model",
                "weights_artifact",
                "learning_rate",
                "seed",
                "stochastic",
            ),
        )


__all__ = [
    "AdaptiveAgentMechanismMethod",
    "IncomeTaxMechanismMethod",
    "LaborMarketMechanismMethod",
    "QueueMechanismMethod",
    "RegisteredAgentBooleanSlotSetMethod",
    "RUNTIME_MECHANISM_METHOD_AUTHORITY_SCOPE",
    "TaxSubsidyMechanismMethod",
]
