from __future__ import annotations

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.ir import analytics
from polisyos.ir.analytics import sensitivity
from polisyos.ir.analytics.sensitivity import (
    BinaryRiskSensitivityResult,
    EValueResult,
    SensitivityResult,
    load_sensitivity_result,
    persist_sensitivity_result,
)
from polisyos.schemas.abi_models import CompatMode
from polisyos.schemas.abi_models.catalog import IR_ABI_MODELS


def test_sensitivity_result_rejects_invalid_e_value() -> None:
    with pytest.raises(ValueError, match="E-value must be >= 1.0"):
        SensitivityResult(e_value=0.99)


def test_binary_risk_has_a_distinct_strict_sensitivity_abi() -> None:
    entries = {entry.abi_key: entry for entry in IR_ABI_MODELS}
    legacy = entries["causal_sensitivity_result"]
    current = entries["causal_sensitivity_result_v1_1"]
    assert legacy.compat_mode is current.compat_mode is CompatMode.STRICT
    assert legacy.fqn.endswith(".SensitivityResult")
    assert current.fqn.endswith(".BinaryRiskSensitivityResult")
    assert legacy.schema_file == "sensitivity_result.schema.json"
    assert current.schema_file == "sensitivity_result_v1_1.schema.json"
    assert "binary_risk_candidate" not in SensitivityResult.model_json_schema()["properties"]
    candidate_schema = BinaryRiskSensitivityResult.model_json_schema()
    assert candidate_schema["properties"]["schema_version"]["const"] == "1.1"
    assert "binary_risk_candidate" in candidate_schema["required"]
    assert candidate_schema["additionalProperties"] is False


def test_binary_sensitivity_facade_reuses_the_canonical_objects() -> None:
    names = (
        "BinaryRiskSensitivityCandidate",
        "BinaryRiskSensitivityResult",
        "SensitivityResult",
        "load_sensitivity_result",
        "persist_sensitivity_result",
        "validate_binary_event_estimand",
    )
    assert set(names) <= set(analytics.__all__)
    assert all(getattr(analytics, name) is getattr(sensitivity, name) for name in names)


def test_sensitivity_result_persist_roundtrip(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    result = SensitivityResult(
        e_value=2.12,
        e_value_ci_lower=1.45,
        conversion_method="ate_to_rr_log",
        e_value_result=EValueResult(
            raw_effect=0.42,
            rr_equivalent=1.52,
            method="ate_to_rr_log",
            ci_rr=(1.1, 1.9),
            ci_crosses_null=False,
        ),
        robustness_value=0.12,
        partial_r2_treatment=0.08,
        rosenbaum_gamma=1.4,
        rosenbaum_p_value=0.08,
        interpretation="E-value=2.120; RV=0.120; Rosenbaum_Gamma=1.400; combined_assessment=robust.",
        is_robust=True,
    )

    ref = persist_sensitivity_result(_ensure_ir_artifact_store(store), result)
    loaded = load_sensitivity_result(_ensure_ir_artifact_store(store), ref)

    assert ref.kind == "ir.sensitivity_result"
    assert loaded == result
