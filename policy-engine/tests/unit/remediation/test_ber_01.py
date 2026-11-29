"""BER-01 characterization and RED tests for BERL explanation profiles."""

from __future__ import annotations

import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from pydantic import ValidationError as PydanticValidationError

from polisyos.berl import validate_explanation_bundle
from polisyos.berl.adapters.protocol import (
    AssumptionReport,
    ExplanationContext,
    RawExplanation,
    ScalarModel,
    UnavailableAdapter,
    UncertaintyReport,
)
from polisyos.berl.adapters.shap_kernel import KernelSHAPAdapter
from polisyos.berl.adapters.shap_tree import TreeSHAPAdapter
from polisyos.berl.contracts.explanation_bundle import ExplanationBundle
from polisyos.berl.contracts.schema import (
    generated_explanation_bundle_schema,
    write_explanation_bundle_schema,
)
from polisyos.berl.service import (
    _BUILTIN_EFFECTIVE_METHODS,
    ExplanationOrchestrator,
    ExplanationRequest,
    _effective_request_key,
    _freeze,
    _freeze_immutable_configuration,
    default_adapters,
)

POLICY_ENGINE_ROOT = Path(__file__).resolve().parents[3]
PERSISTED_SCHEMA_PATH = (
    POLICY_ENGINE_ROOT
    / "src"
    / "polisyos"
    / "berl"
    / "contracts"
    / "explanation_bundle.schema.json"
)


def _persisted_validator() -> Draft202012Validator:
    schema = json.loads(PERSISTED_SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


def _full_payload(*, schema_version: str = "1.0.0") -> dict[str, Any]:
    """Return one complete payload suitable for both schema profiles."""

    return {
        "schema_version": schema_version,
        "bundle_id": "bundle-ber-01",
        "created_at": "2026-09-21T00:00:00Z",
        "faithfulness_claim": "bounded",
        "display_policy": "limited",
        "model": {
            "model_id": "fake-model",
            "model_hash": "sha256:fake-model",
            "model_class": "in-memory-two-feature",
            "training_data_hash": "sha256:training",
            "calibration_ref": "calibration://fixture",
        },
        "prediction": {
            "prediction_id": "prediction-ber-01",
            "row_id": "row-1",
            "output_name": "score",
            "output_scale": "score",
            "raw_score": 8.0,
            "display_score": 0.8,
            "decision_threshold": 0.5,
        },
        "feature_context": {
            "feature_values_ref": "inline://features/row-1",
            "feature_schema_version": "features-1",
            "constraints_ref": "constraints://none",
            "missingness_policy": "model_native",
        },
        "assumptions": {
            "explanation_question": "local_prediction_drivers",
            "perturbation_distribution": {
                "name": "empirical",
                "radius": 0.5,
                "categorical_policy": "preserve",
                "continuous_policy": "uniform",
                "support_constraints": "none",
            },
            "feature_dependence_policy": {
                "primary": "marginal",
                "alternatives_tested": ["conditional"],
                "causal_claim_made": False,
            },
            "background_data": {
                "dataset_ref": "inline://background",
                "n": 2,
                "sampling_policy": "fixture",
            },
        },
        "redundancy": {"clusters": []},
        "methods": [
            {
                "method_id": "kernel_shap",
                "library": "polisyos",
                "library_version": "test",
                "scope": "local",
                "params": {"background_n": 2},
                "assumptions": {"causal_claim_made": False},
                "attributions": [
                    {"feature": "x1", "value": 2.0},
                    {"feature": "x2", "value": 6.0},
                ],
                "group_attributions": [],
                "infidelity": {
                    "loss": "squared_reconstruction_error",
                    "point_estimate": 0.0,
                    "upper_bound": 0.0,
                    "confidence": 0.95,
                    "n_eval_perturbations": 1,
                    "residual_cap": 1.0,
                    "bound_type": "empirical",
                    "evaluation_split": "heldout",
                },
                "stability": {
                    "bootstrap_runs": 0,
                    "seed_policy": "fixed",
                    "max_rank_shift_top5": 0,
                },
            }
        ],
        "disagreement": {
            "methods_compared": ["kernel_shap"],
            "top_k": 5,
            "top_k_jaccard_median": 1.0,
            "kendall_tau_median": 1.0,
            "magnitude_l1_median": 0.0,
            "sign_conflict_features": [],
            "redundancy_adjusted_conflicts": [],
            "uncertainty_summary": "none",
            "flags": [],
        },
        "validity": {
            "support_check": {
                "ood_rate_eval_perturbations": 0.0,
                "constraint_violation_rate": 0.0,
            },
            "use_restrictions": [],
        },
        "audit": {
            "code_version": "ber-01-test",
            "random_seeds": [7],
            "artifact_refs": ["artifact://ber-01"],
        },
    }


def _minimal_input_payload() -> dict[str, Any]:
    """Return the construction-input form with supported defaults omitted."""

    return {
        "bundle_id": "bundle-ber-01-input",
        "created_at": "2026-09-21T00:00:00Z",
        "model": {
            "model_id": "fake-model",
            "model_hash": "sha256:fake-model",
            "model_class": "in-memory-two-feature",
        },
        "prediction": {
            "prediction_id": "prediction-input",
            "row_id": "row-1",
            "output_name": "score",
            "output_scale": "score",
            "raw_score": 8.0,
        },
        "feature_context": {
            "feature_values_ref": "inline://features/row-1",
            "feature_schema_version": "features-1",
        },
        "assumptions": {
            "perturbation_distribution": {"name": "empirical"},
            "feature_dependence_policy": {"primary": "marginal"},
        },
        "audit": {"code_version": "ber-01-test"},
    }


def _context(
    *,
    feature_names: tuple[str, ...] = ("x1", "x2"),
    background_rows: list[dict[str, float]] | None = None,
    max_exact_features: int | None = None,
) -> ExplanationContext:
    params: dict[str, object] = {}
    if background_rows is not None:
        params["background_rows"] = background_rows
    if max_exact_features is not None:
        params["max_exact_shap_features"] = max_exact_features
    return ExplanationContext(
        feature_names=feature_names,
        output_scale="score",
        perturbation_distribution="empirical",
        feature_dependence_policy="marginal",
        confidence=0.95,
        random_seed=7,
        params=params,
    )


def _linear_model(*, x1_weight: float = 2.0, x2_weight: float = 3.0):
    def predict(features: dict[str, float]) -> float:
        return x1_weight * features["x1"] + x2_weight * features["x2"]

    return predict


def _request(
    *,
    methods: tuple[str, ...],
    background_rows: tuple[dict[str, float], ...] = (
        {"x1": 0.0, "x2": 0.0},
        {"x1": 1.0, "x2": 1.0},
    ),
    adapter_params: dict[str, object] | None = None,
    feature_dependence_policy: str = "conditional_observational",
    x: dict[str, float] | None = None,
) -> ExplanationRequest:
    return ExplanationRequest(
        x=x if x is not None else {"x1": 1.0, "x2": 2.0},
        feature_names=("x1", "x2"),
        methods=methods,
        feature_dependence_policy=feature_dependence_policy,
        model_id="fake-model",
        model_hash="sha256:fake-model",
        model_class="in-memory-two-feature",
        prediction_id="prediction-ber-01",
        row_id="row-1",
        background_rows=background_rows,
        n_eval_perturbations=1,
        random_seed=7,
        include_redundancy=False,
        adapter_params=adapter_params or {"max_exact_shap_features": 2},
    )


@dataclass
class _CountingModel:
    """Two-feature in-memory model that records every real invocation."""

    x1_weight: float = 2.0
    x2_weight: float = 3.0
    calls: list[dict[str, float]] = field(default_factory=list)

    def __call__(self, features: dict[str, float]) -> float:
        row = {name: float(value) for name, value in features.items()}
        self.calls.append(row)
        return self.x1_weight * row["x1"] + self.x2_weight * row["x2"]


class _SelfLabelingKernelAdapter(KernelSHAPAdapter):
    """Exercise service identity when an adapter result reports a false label."""

    def explain(
        self,
        model: ScalarModel,
        x: Mapping[str, float],
        context: ExplanationContext,
    ) -> RawExplanation:
        raw = super().explain(model, x, context)
        return replace(
            raw,
            method_id="adapter-claimed-method",
            effective_method_id="adapter-claimed-effective",
            params={
                **raw.params,
                "effective_method_id": "adapter-claimed-effective",
                "reused_method_index": 0,
            },
        )


class _KernelDelegatingBehavior:
    """Forward one custom adapter configuration to the real empirical kernel."""

    __slots__ = ()

    method_id: str
    max_exact_features: int

    @property
    def effective_method_id(self) -> str:
        return "kernel_shap"

    def _kernel(self) -> KernelSHAPAdapter:
        return KernelSHAPAdapter(max_exact_features=self.max_exact_features)

    def explain(
        self,
        model: ScalarModel,
        x: Mapping[str, float],
        context: ExplanationContext,
    ) -> RawExplanation:
        return self._kernel().explain(model, x, context)

    def reconstruct_delta(
        self,
        explanation: RawExplanation,
        perturbation: Mapping[str, float],
    ) -> float:
        return self._kernel().reconstruct_delta(explanation, perturbation)

    def estimator_uncertainty(self, explanation: RawExplanation) -> UncertaintyReport:
        return self._kernel().estimator_uncertainty(explanation)

    def assumptions(self, context: ExplanationContext) -> AssumptionReport:
        return self._kernel().assumptions(context)


class _OpaqueConfiguredKernelAdapter(_KernelDelegatingBehavior):
    """Custom protocol adapter with mutable configuration that is not enumerable."""

    method_id = "opaque_configured"

    def __init__(
        self, max_exact_features: int, *, mutate_after_first_success: bool = False
    ) -> None:
        self.max_exact_features = max_exact_features
        self.mutate_after_first_success = mutate_after_first_success
        self.explain_calls = 0

    def explain(
        self,
        model: ScalarModel,
        x: Mapping[str, float],
        context: ExplanationContext,
    ) -> RawExplanation:
        self.explain_calls += 1
        raw = self._kernel().explain(model, x, context)
        if self.mutate_after_first_success and self.explain_calls == 1:
            self.max_exact_features = 1
        return raw


@dataclass(frozen=True, slots=True)
class _TypedConfiguredKernelAdapter(_KernelDelegatingBehavior):
    """Custom frozen/slotted adapter whose complete configuration is enumerable."""

    method_id: str
    max_exact_features: int
    calls: ClassVar[list[int]] = []

    def explain(
        self,
        model: ScalarModel,
        x: Mapping[str, float],
        context: ExplanationContext,
    ) -> RawExplanation:
        type(self).calls.append(1)
        return _KernelDelegatingBehavior.explain(self, model, x, context)


@dataclass(frozen=True, slots=True)
class _TypedBooleanLimitKernelAdapter(_KernelDelegatingBehavior):
    """Custom adapter whose bool and integer settings have distinct meanings."""

    method_id: str
    config: bool | int

    @property
    def max_exact_features(self) -> int:
        return 2 if self.config is True else int(self.config)


class _OpaqueLimit:
    __slots__ = ("limit",)

    def __init__(self, limit: int) -> None:
        self.limit = limit

    def __repr__(self) -> str:
        return "<same-repr-for-distinct-limits>"


@dataclass(frozen=True, slots=True)
class _TypedOpaqueConfiguredKernelAdapter(_KernelDelegatingBehavior):
    """Dataclass adapter with a nested opaque configuration value."""

    method_id: str
    config: _OpaqueLimit

    @property
    def max_exact_features(self) -> int:
        return self.config.limit


class _HiddenDictionaryKernelAdapter(KernelSHAPAdapter):
    """Custom subclass hides its dynamic result-affecting state from hasattr."""

    def __init__(self, hidden_limit: int) -> None:
        super().__init__()
        object.__setattr__(self, "_hidden_limit", hidden_limit)

    def __getattribute__(self, name: str) -> object:
        if name == "__dict__":
            raise AttributeError(name)
        return super().__getattribute__(name)

    def explain(
        self,
        model: ScalarModel,
        x: Mapping[str, float],
        context: ExplanationContext,
    ) -> RawExplanation:
        return KernelSHAPAdapter(
            max_exact_features=object.__getattribute__(self, "_hidden_limit")
        ).explain(model, x, context)


def test_freezers_preserve_scalar_and_mapping_key_types() -> None:
    for freeze in (_freeze, _freeze_immutable_configuration):
        assert freeze(True) != freeze(1)
        assert freeze(1) != freeze(1.0)
        assert freeze(1) != freeze("1")
        assert freeze({"limit": True}) != freeze({"limit": 1})
        assert freeze({True: "limit"}) != freeze({1: "limit"})


def test_bool_and_integer_adapter_limits_are_distinct_at_the_runtime_cache() -> None:
    first = _TypedBooleanLimitKernelAdapter(method_id="typed_limit", config=True)
    second = _TypedBooleanLimitKernelAdapter(method_id="typed_limit", config=1)
    request = replace(
        _request(
            methods=("bool_limit", "integer_limit"),
            feature_dependence_policy="marginal_interventional",
        ),
        adapter_params={},
    )

    bundle = ExplanationOrchestrator(
        adapters={"bool_limit": first, "integer_limit": second}
    ).explain(_CountingModel(), request)

    first_method, second_method = bundle.methods
    assert first_method.scope == "local"
    assert second_method.scope == "diagnostic"
    assert second_method.attributions == []
    assert "exponential" in str(second_method.params["diagnostic"])


def test_default_cache_allowlist_matches_exact_registered_builtin_types() -> None:
    registered_types = {
        type(adapter)
        for adapter in default_adapters().values()
        if type(adapter) is not UnavailableAdapter
    }

    assert registered_types == set(_BUILTIN_EFFECTIVE_METHODS)


def test_hidden_dynamic_subclass_state_cannot_reuse_another_adapter_result() -> None:
    first = _HiddenDictionaryKernelAdapter(hidden_limit=2)
    second = _HiddenDictionaryKernelAdapter(hidden_limit=1)
    request = replace(
        _request(
            methods=("hidden_first", "hidden_second"),
            feature_dependence_policy="marginal_interventional",
        ),
        adapter_params={},
    )

    bundle = ExplanationOrchestrator(
        adapters={"hidden_first": first, "hidden_second": second}
    ).explain(_CountingModel(), request)

    first_method, second_method = bundle.methods
    assert first_method.scope == "local"
    assert second_method.scope == "diagnostic"
    assert second_method.attributions == []
    assert "exponential" in str(second_method.params["diagnostic"])


def test_custom_frozen_dataclass_adapters_execute_each_selected_route() -> None:
    request = replace(
        _request(
            methods=("custom_first", "custom_second"),
            feature_dependence_policy="marginal_interventional",
        ),
        adapter_params={},
    )
    first = _TypedConfiguredKernelAdapter(method_id="same-custom", max_exact_features=2)
    second = _TypedConfiguredKernelAdapter(method_id="same-custom", max_exact_features=2)
    model = _CountingModel()
    _TypedConfiguredKernelAdapter.calls.clear()

    bundle = ExplanationOrchestrator(
        adapters={"custom_first": first, "custom_second": second}
    ).explain(model, request)

    assert [method.scope for method in bundle.methods] == ["local", "local"]
    assert len(_TypedConfiguredKernelAdapter.calls) == 2


def test_full_bundle_is_accepted_by_both_input_and_persisted_profiles() -> None:
    payload = _full_payload()

    bundle = ExplanationBundle.model_validate(payload)
    _persisted_validator().validate(bundle.model_dump(mode="json"))


def test_construction_input_profile_keeps_supported_defaults_explicitly_distinct() -> None:
    payload = _minimal_input_payload()

    bundle = ExplanationBundle.model_validate(payload)

    assert bundle.schema_version == "1.0.0"
    assert bundle.methods == []
    with pytest.raises(JsonSchemaValidationError):
        _persisted_validator().validate(payload)


def test_generated_schema_matches_persisted_schema_content(tmp_path: Path) -> None:
    persisted_bytes = PERSISTED_SCHEMA_PATH.read_bytes()
    persisted = json.loads(persisted_bytes)
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    write_explanation_bundle_schema(first)
    write_explanation_bundle_schema(second)

    assert generated_explanation_bundle_schema() == persisted
    assert first.read_bytes() == second.read_bytes() == persisted_bytes


def test_nested_empty_objects_are_rejected_by_both_profiles() -> None:
    payload = _full_payload()
    payload["model"] = {}

    with pytest.raises(PydanticValidationError):
        ExplanationBundle.model_validate(payload)
    with pytest.raises(JsonSchemaValidationError):
        _persisted_validator().validate(payload)


def test_nested_extra_fields_are_rejected_by_both_profiles() -> None:
    payload = _full_payload()
    payload["model"]["unclaimed"] = "must be rejected"

    with pytest.raises(PydanticValidationError):
        ExplanationBundle.model_validate(payload)
    with pytest.raises(JsonSchemaValidationError):
        _persisted_validator().validate(payload)


def test_unknown_version_is_rejected_by_persisted_profile_only() -> None:
    payload = _full_payload(schema_version="9.9.9")

    bundle = ExplanationBundle.model_validate(payload)

    assert bundle.schema_version == "9.9.9"
    with pytest.raises(JsonSchemaValidationError):
        _persisted_validator().validate(payload)


def test_effective_request_changes_keep_model_and_background_distinct() -> None:
    adapter = KernelSHAPAdapter()
    x = {"x1": 1.0, "x2": 2.0}
    zero_background = [{"x1": 0.0, "x2": 0.0}]
    unit_background = [{"x1": 1.0, "x2": 1.0}]

    zero_result = adapter.explain(
        _linear_model(),
        x,
        _context(background_rows=zero_background, max_exact_features=2),
    )
    unit_result = adapter.explain(
        _linear_model(),
        x,
        _context(background_rows=unit_background, max_exact_features=2),
    )
    changed_model_result = adapter.explain(
        _linear_model(x1_weight=4.0),
        x,
        _context(background_rows=zero_background, max_exact_features=2),
    )

    assert zero_result.attributions != unit_result.attributions
    assert zero_result.attributions != changed_model_result.attributions


def test_orchestrator_cache_key_includes_model_background_and_adapter_parameters() -> None:
    orchestrator = ExplanationOrchestrator()
    base_request = _request(
        methods=("kernel_shap",),
        feature_dependence_policy="marginal_interventional",
    )
    base_model = _CountingModel()
    base_bundle = orchestrator.explain(base_model, base_request)
    base_method = base_bundle.methods[0]
    base_attributions = base_method.attributions
    base_baseline_values = base_method.params["baseline_values"]

    changed_model_bundle = orchestrator.explain(
        _CountingModel(x1_weight=4.0),
        replace(
            base_request,
            model_id="fake-model-changed",
            model_hash="sha256:fake-model-changed",
        ),
    )
    changed_model_method = changed_model_bundle.methods[0]

    changed_background_request = replace(
        base_request,
        background_rows=(
            {"x1": 10.0, "x2": 10.0},
            {"x1": 11.0, "x2": 11.0},
        ),
    )
    changed_background_bundle = orchestrator.explain(base_model, changed_background_request)
    changed_background_method = changed_background_bundle.methods[0]

    changed_parameter_bundle = orchestrator.explain(
        base_model,
        replace(
            base_request,
            adapter_params={"max_exact_shap_features": 1},
        ),
    )
    changed_parameter_method = changed_parameter_bundle.methods[0]

    assert changed_model_bundle.model.model_hash == "sha256:fake-model-changed"
    assert changed_model_method.attributions != base_attributions
    assert changed_background_method.params["baseline_values"] != base_baseline_values
    assert changed_background_method.attributions != base_attributions
    assert changed_parameter_method.scope == "diagnostic"
    assert "exponential" in str(changed_parameter_method.params["diagnostic"])


def test_effective_request_key_partitions_changed_input_vectors() -> None:
    request = _request(
        methods=("kernel_shap",),
        feature_dependence_policy="marginal_interventional",
    )
    changed_request = replace(request, x={"x1": 4.0, "x2": 2.0})
    adapter = default_adapters()["kernel_shap"]
    assert isinstance(adapter, KernelSHAPAdapter)
    model = _CountingModel()
    context = ExplanationContext(
        feature_names=request.feature_names,
        output_scale=request.output_scale,
        perturbation_distribution=request.perturbation_policy,
        feature_dependence_policy=request.feature_dependence_policy,
        confidence=request.confidence,
        random_seed=request.random_seed,
        params={
            **dict(request.adapter_params),
            "background_rows": tuple(request.background_rows),
            "lime_radius": request.perturbation_radius,
        },
    )

    base_key = _effective_request_key(
        model=model,
        request=request,
        context=context,
        adapter=adapter,
        effective_method_id="kernel_shap",
    )
    changed_key = _effective_request_key(
        model=model,
        request=changed_request,
        context=context,
        adapter=adapter,
        effective_method_id="kernel_shap",
    )

    assert base_key is not None
    assert changed_key is not None
    assert base_key != changed_key

    orchestrator = ExplanationOrchestrator()
    base_bundle = orchestrator.explain(model, request)
    changed_bundle = orchestrator.explain(model, changed_request)
    base_attributions = tuple(
        (item.feature, item.value) for item in base_bundle.methods[0].attributions
    )
    changed_attributions = tuple(
        (item.feature, item.value) for item in changed_bundle.methods[0].attributions
    )
    assert base_attributions != changed_attributions


def test_kernel_shap_preserves_feature_count_and_empty_background_guards() -> None:
    adapter = KernelSHAPAdapter()
    with pytest.raises(ValueError, match="exponential"):
        adapter.explain(
            _linear_model(),
            {"x1": 1.0, "x2": 2.0, "x3": 3.0},
            _context(
                feature_names=("x1", "x2", "x3"),
                background_rows=[{"x1": 0.0, "x2": 0.0, "x3": 0.0}],
                max_exact_features=2,
            ),
        )

    with pytest.raises(ValueError, match="must not be empty"):
        adapter.explain(
            _linear_model(),
            {"x1": 1.0, "x2": 2.0},
            _context(background_rows=[], max_exact_features=2),
        )


def test_kernel_shap_does_not_mutate_input_or_persisted_background_rows() -> None:
    adapter = KernelSHAPAdapter()
    x = {"x1": 1.0, "x2": 2.0}
    background_rows = [{"x1": 0.0, "x2": 0.0}, {"x1": 1.0, "x2": 1.0}]
    original_x = deepcopy(x)
    original_background_rows = deepcopy(background_rows)

    adapter.explain(
        _linear_model(),
        x,
        _context(background_rows=background_rows, max_exact_features=2),
    )

    assert x == original_x
    assert background_rows == original_background_rows


def test_marginal_aliases_preserve_requested_ids_and_share_effective_identity() -> None:
    model = _CountingModel()
    request = _request(
        methods=("kernel_shap", "kernel_shap_marginal"),
        feature_dependence_policy="marginal_interventional",
    )

    bundle = ExplanationOrchestrator().explain(model, request)
    by_requested_id = {method.method_id: method.model_dump() for method in bundle.methods}

    assert by_requested_id["kernel_shap"]["requested_method_id"] == "kernel_shap"
    assert by_requested_id["kernel_shap_marginal"]["requested_method_id"] == "kernel_shap_marginal"
    assert by_requested_id["kernel_shap"]["effective_method_id"] == "kernel_shap"
    assert by_requested_id["kernel_shap_marginal"]["effective_method_id"] == "kernel_shap"


def test_marginal_aliases_share_one_raw_calculation_and_are_not_disagreement_methods() -> None:
    one_alias_model = _CountingModel()
    one_alias_bundle = ExplanationOrchestrator().explain(
        one_alias_model,
        _request(
            methods=("kernel_shap",),
            feature_dependence_policy="marginal_interventional",
        ),
    )

    two_alias_model = _CountingModel()
    two_alias_bundle = ExplanationOrchestrator().explain(
        two_alias_model,
        _request(
            methods=("kernel_shap", "kernel_shap_marginal"),
            feature_dependence_policy="marginal_interventional",
        ),
    )

    assert len(two_alias_model.calls) == len(one_alias_model.calls)
    assert two_alias_bundle.disagreement is None
    assert one_alias_bundle.methods[0].method_id == "kernel_shap"


@pytest.mark.parametrize(
    "alias_order",
    [
        ("tree_shap", "kernel_shap", "kernel_shap_marginal"),
        ("kernel_shap", "kernel_shap_marginal", "tree_shap"),
        ("kernel_shap_marginal", "tree_shap", "kernel_shap"),
    ],
)
def test_tree_and_kernel_aliases_preserve_request_but_compare_one_profile(
    alias_order: tuple[str, ...],
) -> None:
    aliases_model = _CountingModel()
    aliases = (
        *alias_order,
        alias_order[0],
        "kernel_shap_conditional",
        "gradient",
        "finite_difference_gradient",
        "lime",
    )
    aliases_bundle = ExplanationOrchestrator().explain(
        aliases_model,
        _request(methods=aliases, feature_dependence_policy="marginal_interventional"),
    )

    comparison_model = _CountingModel()
    comparison_bundle = ExplanationOrchestrator().explain(
        comparison_model,
        _request(
            methods=("kernel_shap", "gradient", "lime"),
            feature_dependence_policy="marginal_interventional",
        ),
    )

    assert len(aliases_bundle.methods) == len(aliases)
    assert [method.method_id for method in aliases_bundle.methods] == list(aliases)
    assert all(method.requested_method_id == method.method_id for method in aliases_bundle.methods)
    assert all(
        method.effective_method_id == "kernel_shap"
        for method in aliases_bundle.methods
        if method.method_id in {"kernel_shap", "kernel_shap_marginal", "tree_shap"}
    )
    tree_methods = [method for method in aliases_bundle.methods if method.method_id == "tree_shap"]
    kernel_methods = [
        method
        for method in aliases_bundle.methods
        if method.method_id in {"kernel_shap", "kernel_shap_marginal"}
    ]
    assert tree_methods
    assert all(method.fallback for method in tree_methods)
    assert all("empirical" in str(method.fallback_reason).lower() for method in tree_methods)
    assert all(method.assumptions["tree_exactness_claimed"] is False for method in tree_methods)
    assert kernel_methods
    assert all(not method.fallback for method in kernel_methods)
    assert all(method.fallback_reason is None for method in kernel_methods)
    assert all("tree_exactness_claimed" not in method.assumptions for method in kernel_methods)
    conditional_methods = [
        method for method in aliases_bundle.methods if method.method_id == "kernel_shap_conditional"
    ]
    assert len(conditional_methods) == 1
    assert conditional_methods[0].scope == "diagnostic"
    assert conditional_methods[0].attributions == []
    gradient_methods = [
        method
        for method in aliases_bundle.methods
        if method.method_id in {"gradient", "finite_difference_gradient"}
    ]
    assert all(
        method.effective_method_id == "finite_difference_gradient" for method in gradient_methods
    )
    assert aliases_bundle.disagreement is not None
    assert aliases_bundle.disagreement.methods_compared == [
        "kernel_shap",
        "finite_difference_gradient",
        "lime",
    ]
    assert (
        aliases_bundle.disagreement.methods_compared
        == comparison_bundle.disagreement.methods_compared
    )
    effective_alias_results = [
        method
        for method in aliases_bundle.methods
        if method.method_id in {"kernel_shap", "kernel_shap_marginal", "tree_shap"}
    ]
    assert len(effective_alias_results) == 4
    expected_attributions = tuple(
        (item.feature, item.value) for item in effective_alias_results[0].attributions
    )
    assert all(
        tuple((item.feature, item.value) for item in method.attributions) == expected_attributions
        for method in effective_alias_results[1:]
    )
    assert len(aliases_model.calls) == len(comparison_model.calls)
    assert all(
        method.infidelity is not None
        and method.infidelity.confidence == pytest.approx(1.0 - (0.05 / len(aliases)))
        for method in aliases_bundle.methods
        if method.scope != "diagnostic"
    )


def test_conditional_adapter_alias_cannot_reuse_a_marginal_cache_entry() -> None:
    model = _CountingModel()
    adapters = default_adapters()
    adapters["conditional_alias"] = KernelSHAPAdapter(method_id="kernel_shap_conditional")

    bundle = ExplanationOrchestrator(adapters=adapters).explain(
        model,
        _request(
            methods=("kernel_shap", "conditional_alias"),
            feature_dependence_policy="marginal_interventional",
        ),
    )

    marginal_method, unsupported_method = bundle.methods
    assert marginal_method.scope == "local"
    assert marginal_method.attributions
    assert unsupported_method.method_id == "conditional_alias"
    assert unsupported_method.scope == "diagnostic"
    assert unsupported_method.attributions == []
    assert "verified conditional law" in str(unsupported_method.params["diagnostic"])
    assert bundle.disagreement is None


def test_service_uses_selected_adapter_identity_not_raw_self_label() -> None:
    bundle = ExplanationOrchestrator(
        adapters={"selected_kernel": _SelfLabelingKernelAdapter(method_id="selected_kernel")}
    ).explain(
        _CountingModel(),
        _request(
            methods=("selected_kernel",),
            feature_dependence_policy="marginal_interventional",
        ),
    )

    method = bundle.methods[0]
    assert method.method_id == "selected_kernel"
    assert method.requested_method_id == "selected_kernel"
    assert method.effective_method_id == "kernel_shap"
    assert method.params["effective_method_id"] == "kernel_shap"
    assert "adapter-claimed-effective" not in method.model_dump_json()
    assert "reused_method_index" not in method.params


def test_alias_cache_keeps_distinct_adapter_configuration_separate() -> None:
    model = _CountingModel()
    adapters = {
        "kernel_shap": KernelSHAPAdapter(max_exact_features=2),
        "configured_alias": KernelSHAPAdapter(
            method_id="configured_alias",
            max_exact_features=3,
        ),
    }
    request = replace(
        _request(
            methods=("kernel_shap", "configured_alias"),
            feature_dependence_policy="marginal_interventional",
        ),
        adapter_params={},
    )

    bundle = ExplanationOrchestrator(adapters=adapters).explain(model, request)

    baseline_model = _CountingModel()
    ExplanationOrchestrator(adapters={"kernel_shap": adapters["kernel_shap"]}).explain(
        baseline_model,
        replace(request, methods=("kernel_shap",)),
    )

    assert all(method.effective_method_id == "kernel_shap" for method in bundle.methods)
    assert bundle.disagreement is None
    assert len(model.calls) > len(baseline_model.calls)
    assert all("reused_method_index" not in method.params for method in bundle.methods)
    assert "missing_disagreement_report" in validate_explanation_bundle(bundle).violations


def test_distinct_opaque_adapter_configs_do_not_share_cached_results() -> None:
    first = _OpaqueConfiguredKernelAdapter(max_exact_features=2)
    second = _OpaqueConfiguredKernelAdapter(max_exact_features=1)
    request = replace(
        _request(
            methods=("opaque_first", "opaque_second"),
            feature_dependence_policy="marginal_interventional",
        ),
        adapter_params={},
    )

    bundle = ExplanationOrchestrator(
        adapters={"opaque_first": first, "opaque_second": second}
    ).explain(_CountingModel(), request)

    first_method, second_method = bundle.methods
    assert first.explain_calls == 1
    assert second.explain_calls == 1
    assert first_method.scope == "local"
    assert second_method.scope == "diagnostic"
    assert second_method.attributions == []
    assert "exponential" in str(second_method.params["diagnostic"])


def test_same_opaque_adapter_rechecks_mutable_config_between_routes() -> None:
    adapter = _OpaqueConfiguredKernelAdapter(
        max_exact_features=2,
        mutate_after_first_success=True,
    )
    request = replace(
        _request(
            methods=("before_mutation", "after_mutation"),
            feature_dependence_policy="marginal_interventional",
        ),
        adapter_params={},
    )

    bundle = ExplanationOrchestrator(
        adapters={"before_mutation": adapter, "after_mutation": adapter}
    ).explain(_CountingModel(), request)

    first_method, second_method = bundle.methods
    assert adapter.explain_calls == 2
    assert first_method.scope == "local"
    assert second_method.scope == "diagnostic"
    assert second_method.attributions == []
    assert "exponential" in str(second_method.params["diagnostic"])


def test_frozen_dataclass_configurations_do_not_collide() -> None:
    first = _TypedConfiguredKernelAdapter(method_id="typed", max_exact_features=2)
    second = _TypedConfiguredKernelAdapter(method_id="typed", max_exact_features=1)
    request = replace(
        _request(
            methods=("typed_first", "typed_second"),
            feature_dependence_policy="marginal_interventional",
        ),
        adapter_params={},
    )

    bundle = ExplanationOrchestrator(
        adapters={"typed_first": first, "typed_second": second}
    ).explain(_CountingModel(), request)

    first_method, second_method = bundle.methods
    assert first_method.scope == "local"
    assert second_method.scope == "diagnostic"
    assert second_method.attributions == []
    assert "exponential" in str(second_method.params["diagnostic"])


def test_opaque_nested_dataclass_configuration_disables_reuse() -> None:
    first = _TypedOpaqueConfiguredKernelAdapter(
        method_id="typed_opaque",
        config=_OpaqueLimit(2),
    )
    second = _TypedOpaqueConfiguredKernelAdapter(
        method_id="typed_opaque",
        config=_OpaqueLimit(1),
    )
    request = replace(
        _request(
            methods=("opaque_nested_first", "opaque_nested_second"),
            feature_dependence_policy="marginal_interventional",
        ),
        adapter_params={},
    )

    bundle = ExplanationOrchestrator(
        adapters={"opaque_nested_first": first, "opaque_nested_second": second}
    ).explain(_CountingModel(), request)

    first_method, second_method = bundle.methods
    assert first_method.scope == "local"
    assert second_method.scope == "diagnostic"
    assert second_method.attributions == []
    assert "exponential" in str(second_method.params["diagnostic"])


def test_kernel_outputs_follow_the_selected_model_and_background() -> None:
    orchestrator = ExplanationOrchestrator()
    request = replace(
        _request(
            methods=("kernel_shap",),
            feature_dependence_policy="marginal_interventional",
        ),
        model_hash="sha256:model-a",
    )
    model_a = _CountingModel(x1_weight=2.0, x2_weight=3.0)
    model_b = _CountingModel(x1_weight=5.0, x2_weight=3.0)

    model_a_bundle = orchestrator.explain(model_a, request)
    model_b_bundle = orchestrator.explain(
        model_b,
        replace(request, model_hash="sha256:model-b"),
    )

    model_a_attributions = {
        item.feature: item.value for item in model_a_bundle.methods[0].attributions
    }
    model_b_attributions = {
        item.feature: item.value for item in model_b_bundle.methods[0].attributions
    }
    assert model_a_attributions["x1"] == pytest.approx(1.0)
    assert model_b_attributions["x1"] == pytest.approx(2.5)
    assert model_a.calls
    assert model_b.calls

    def interaction(features: Mapping[str, float]) -> float:
        return features["x1"] * features["x2"]

    background_a = replace(
        request,
        model_hash="sha256:interaction-model",
        x={"x1": 1.0, "x2": 0.0},
        background_rows=({"x1": 0.0, "x2": 0.0},),
    )
    background_b = replace(
        background_a,
        background_rows=({"x1": 0.0, "x2": 1.0},),
    )
    first_background_bundle = orchestrator.explain(interaction, background_a)
    second_background_bundle = orchestrator.explain(interaction, background_b)
    first_background_attributions = {
        item.feature: item.value for item in first_background_bundle.methods[0].attributions
    }
    second_background_attributions = {
        item.feature: item.value for item in second_background_bundle.methods[0].attributions
    }
    assert first_background_attributions != second_background_attributions


def test_marginal_alias_dedup_preserves_claim_confidence_and_validation_posture() -> None:
    one_claim_request = replace(
        _request(
            methods=("kernel_shap",),
            feature_dependence_policy="marginal_interventional",
        ),
        n_eval_perturbations=5,
        residual_cap=0.019,
    )
    two_claim_request = replace(
        _request(
            methods=("kernel_shap", "kernel_shap_marginal"),
            feature_dependence_policy="marginal_interventional",
        ),
        n_eval_perturbations=5,
        residual_cap=0.019,
    )

    one_claim_bundle = ExplanationOrchestrator().explain(
        _CountingModel(),
        one_claim_request,
    )
    two_claim_bundle = ExplanationOrchestrator().explain(
        _CountingModel(),
        two_claim_request,
    )

    base_confidence = 0.95
    one_claim_confidence = base_confidence
    two_claim_confidence = 1.0 - ((1.0 - base_confidence) / 2)
    one_claim_method = one_claim_bundle.methods[0]

    assert one_claim_request.confidence == base_confidence
    assert two_claim_request.confidence == base_confidence
    assert one_claim_method.infidelity is not None
    assert one_claim_method.infidelity.confidence == pytest.approx(one_claim_confidence)
    assert all(method.infidelity is not None for method in two_claim_bundle.methods)
    assert all(
        method.infidelity is not None
        and method.infidelity.confidence == pytest.approx(two_claim_confidence)
        for method in two_claim_bundle.methods
    )
    assert one_claim_bundle.faithfulness_claim == "bounded"
    assert one_claim_bundle.display_policy == "analyst_display"
    assert two_claim_bundle.faithfulness_claim == "unbounded"
    assert two_claim_bundle.display_policy == "diagnostic_only"
    assert two_claim_bundle.methods[1].params["reused_method_index"] == 0
    assert (
        "alias_only_no_independent_disagreement"
        in validate_explanation_bundle(two_claim_bundle).violations
    )


def test_unavailable_requested_method_keeps_missing_evidence_despite_alias_reuse() -> None:
    request = _request(
        methods=("missing_adapter", "kernel_shap", "kernel_shap_marginal"),
        feature_dependence_policy="marginal_interventional",
    )
    bundle = ExplanationOrchestrator().explain(_CountingModel(), request)
    unavailable, source, alias = bundle.methods

    assert unavailable.effective_method_id is None
    assert unavailable.infidelity is None
    assert alias.attributions == source.attributions
    assert alias.params["reused_method_index"] == 1
    assert bundle.disagreement is None
    assert bundle.display_policy == "diagnostic_only"
    assert bundle.analyst_warning is not None
    assert "method_missing_infidelity_bound" in bundle.analyst_warning
    assert "missing_disagreement_report" in bundle.analyst_warning
    assert "alias_only_no_independent_disagreement" not in bundle.analyst_warning


def test_unsupported_backend_keeps_requested_id_and_existing_diagnostic() -> None:
    unavailable = UnavailableAdapter(
        method_id="custom_explainer",
        diagnostic="conditional backend unavailable",
    )

    bundle = ExplanationOrchestrator(adapters={"custom_explainer": unavailable}).explain(
        _CountingModel(),
        _request(
            methods=("custom_explainer",),
            feature_dependence_policy="marginal_interventional",
        ),
    )

    method = bundle.methods[0]
    assert method.method_id == "custom_explainer"
    assert method.scope == "diagnostic"
    assert method.params["diagnostic"] == "conditional backend unavailable"


def test_default_conditional_kernel_shap_refuses_without_conditional_law() -> None:
    model = _CountingModel()
    request = _request(methods=("kernel_shap",))

    bundle = ExplanationOrchestrator().explain(model, request)

    method = bundle.methods[0]
    assert method.method_id == "kernel_shap"
    assert method.scope == "diagnostic"
    assert method.attributions == []
    assert "conditional law" in str(method.params["diagnostic"]).lower()
    assert bundle.assumptions.feature_dependence_policy.primary == "conditional_observational"
    assert model.calls == [{"x1": 1.0, "x2": 2.0}]


def test_service_request_guard_overrides_custom_kernel_adapter_for_conditional_request() -> None:
    adapter = Mock(spec=KernelSHAPAdapter)
    adapter.method_id = "kernel_shap"
    adapter.effective_method_id = "kernel_shap"

    bundle = ExplanationOrchestrator(adapters={"kernel_shap": adapter}).explain(
        _CountingModel(),
        _request(methods=("kernel_shap",)),
    )

    assert bundle.methods[0].scope == "diagnostic"
    assert bundle.methods[0].attributions == []
    assert "verified conditional law" in bundle.methods[0].params["diagnostic"]
    adapter.explain.assert_not_called()


def test_gaussian_conditional_shapley_discriminator_is_not_mislabeled_marginal() -> None:
    # For standardized Gaussian (X1, X2) with rho=.8 and f(x)=x1 at x=(1, 1),
    # v(empty)=0, v({x1})=1, v({x2})=.8, v({x1,x2})=1, so conditional Shapley is (.6,.4).
    rho = 0.8
    x1_value = 1.0
    x2_value = 1.0
    coalitions = {
        frozenset(): 0.0,
        frozenset({"x1"}): x1_value,
        frozenset({"x2"}): rho * x2_value,
        frozenset({"x1", "x2"}): x1_value,
    }
    conditional_reference = {
        "x1": 0.5
        * (
            coalitions[frozenset({"x1"})]
            - coalitions[frozenset()]
            + coalitions[frozenset({"x1", "x2"})]
            - coalitions[frozenset({"x2"})]
        ),
        "x2": 0.5
        * (
            coalitions[frozenset({"x2"})]
            - coalitions[frozenset()]
            + coalitions[frozenset({"x1", "x2"})]
            - coalitions[frozenset({"x1"})]
        ),
    }
    assert conditional_reference == pytest.approx({"x1": 0.6, "x2": 0.4})

    rows = (
        {"x1": -1.0, "x2": -1.4},
        {"x1": -1.0, "x2": -0.2},
        {"x1": 1.0, "x2": 0.2},
        {"x1": 1.0, "x2": 1.4},
    )
    assert sum(row["x1"] * row["x2"] for row in rows) / len(rows) == pytest.approx(rho)
    assert sum(row["x1"] ** 2 for row in rows) / len(rows) == pytest.approx(1.0)
    assert sum(row["x2"] ** 2 for row in rows) / len(rows) == pytest.approx(1.0)
    conditional_model = _CountingModel(x1_weight=1.0, x2_weight=0.0)
    conditional_bundle = ExplanationOrchestrator().explain(
        conditional_model,
        _request(
            methods=("kernel_shap_conditional",),
            x={"x1": 1.0, "x2": 1.0},
            background_rows=rows,
        ),
    )
    conditional_method = conditional_bundle.methods[0]

    assert conditional_method.method_id == "kernel_shap_conditional"
    assert conditional_method.requested_method_id == "kernel_shap_conditional"
    assert conditional_method.scope == "diagnostic"
    assert conditional_method.attributions == []
    assert "conditional law" in str(conditional_method.params["diagnostic"]).lower()
    assert conditional_model.calls == [{"x1": 1.0, "x2": 1.0}]

    marginal_bundle = ExplanationOrchestrator().explain(
        _CountingModel(x1_weight=1.0, x2_weight=0.0),
        _request(
            methods=("kernel_shap",),
            feature_dependence_policy="marginal_interventional",
            x={"x1": 1.0, "x2": 1.0},
            background_rows=rows,
        ),
    )
    marginal_method = marginal_bundle.methods[0]
    marginal_attributions = {
        attribution.feature: attribution.value for attribution in marginal_method.attributions
    }

    assert marginal_method.scope == "local"
    assert marginal_method.effective_method_id == "kernel_shap"
    assert marginal_attributions == pytest.approx({"x1": 1.0, "x2": 0.0})
    assert marginal_attributions != pytest.approx(conditional_reference)


def test_tree_shap_fallback_is_explicit_and_does_not_claim_tree_exactness() -> None:
    raw = TreeSHAPAdapter().explain(
        _linear_model(),
        {"x1": 1.0, "x2": 2.0},
        _context(
            background_rows=[{"x1": 0.0, "x2": 0.0}],
            max_exact_features=2,
        ),
    )

    assert raw.params.get("requested_method_id") == "tree_shap"
    assert raw.params.get("effective_method_id") == "kernel_shap"
    assert raw.params.get("fallback") is True
    assert "empirical" in str(raw.params.get("fallback_reason", "")).lower()
    assert raw.assumptions["causal_claim_made"] is False
