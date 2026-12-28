from __future__ import annotations

import builtins
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.catalog.ml import shift_diagnostics as shift_module
from polisyos.foundry.methods.catalog.ml.protocols import PredictionResultConsumerInput
from polisyos.foundry.methods.catalog.ml.shift_diagnostics import (
    ShiftDiagnosticEstimator,
    ShiftDiagnosticInput,
    build_shift_diagnostic_report,
    build_shift_reference_comparison_reports,
)
from polisyos.foundry.methods.exceptions import MethodNotFoundError
from polisyos.foundry.methods.ml import ensure_ml_methods_registered
from polisyos.foundry.methods.registry import MethodRegistry
from polisyos.ir.analytics.shift_diagnostics import (
    ShiftDiagnosticReport,
    load_shift_diagnostic_report,
    persist_shift_diagnostic_report,
)
from polisyos.scientist.validation.phase5_preflight import _shift_component


@pytest.fixture(autouse=True)
def _reset_method_globals():
    MethodRegistry.reset_instance()
    MethodDispatcher.reset_instance()
    yield
    MethodRegistry.reset_instance()
    MethodDispatcher.reset_instance()


@pytest.mark.parametrize("n_rows", [255, 256, 257])
def test_mmd_scope_is_consumed_and_survives_serialization(n_rows: int, tmp_path: Path) -> None:
    values = np.zeros((n_rows, 1))
    report = build_shift_diagnostic_report(
        {
            **_base_metadata(),
            "reference_features": values,
            "current_features": values.copy(),
            "feature_types": ("numeric",),
        },
        params={"mmd_permutations": 1},
    )
    reread = ShiftDiagnosticReport.model_validate_json(report.model_dump_json())
    coverage = reread.machine_summary["mmd_coverage"]
    assert coverage["input_reference_rows"] == coverage["input_current_rows"] == n_rows
    assert (
        coverage["evaluated_reference_rows"]
        == coverage["evaluated_current_rows"]
        == min(n_rows, 256)
    )
    if n_rows > 256:
        cas_path = tmp_path / "shift-cas"
        writer = ensure_ir_artifact_store(FileSystemCAS(cas_path))
        ref = persist_shift_diagnostic_report(writer, report)
        reread = load_shift_diagnostic_report(
            ensure_ir_artifact_store(FileSystemCAS(cas_path)), ref
        )
        assert reread.machine_summary["mmd_coverage"] == coverage
        gate = _shift_component({}, [{"shift_diagnostic_report": reread.model_dump(mode="json")}])
        assert gate.status == "warn"
        assert any("power is not established" in warning for warning in gate.warnings)
        assert coverage["selection"] == "uniform_without_replacement"
        assert "mmd_random_sample_may_omit_rare_subgroups" in reread.limitations
        assert reread.global_verdict == "insufficient_power"
        assert reread.readiness_impact.resulting_readiness == "monitor"
        full = build_shift_diagnostic_report(
            {
                **_base_metadata(),
                "reference_features": values,
                "current_features": values.copy(),
                "feature_types": ("numeric",),
            },
            params={"mmd_permutations": 1, "mmd_max_rows": None},
        )
        assert full.machine_summary["mmd_coverage"]["evaluated_current_rows"] == n_rows
        assert full.global_verdict == "insufficient_power"
        assert full.calibration.power_summary["power_evidence_status"] == "not_established"
    else:
        assert coverage["selection"] == "all_rows"
        assert reread.global_verdict == "insufficient_power"


def test_joint_dependence_change_survives_persistence_and_restricts_real_consumers(
    tmp_path: Path,
) -> None:
    # Both features have the exact same values and counts in both windows;
    # only their pairing changes. The linear classifier cannot detect this
    # symmetric example, so the MMD path must carry the joint observation.
    reference = np.tile(np.array([[-1.0, -1.0], [1.0, 1.0]]), (60, 1))
    current = reference.copy()
    current[:, 1] *= -1
    for column in range(2):
        np.testing.assert_array_equal(np.sort(reference[:, column]), np.sort(current[:, column]))
    report = build_shift_diagnostic_report(
        {
            **_base_metadata(),
            "reference_features": reference,
            "current_features": current,
            "feature_types": ("numeric", "numeric"),
        },
        {"mmd_permutations": 39},
    )
    assert report.schema_version == "foundry.shift_diagnostic.v2"
    assert report.marginal_shift.severity_bucket == "none"
    assert report.multivariate_shift is not None
    assert report.multivariate_shift.status == "suspected"
    assert report.multivariate_shift.severity_bucket in {"high", "severe"}
    assert "leading_detector=mmd" in report.multivariate_shift.notes
    assert report.global_verdict == "multivariate_shift"
    assert report.readiness_impact.resulting_readiness == "restricted"
    assert all(detector.calibrated_threshold is None for detector in report.detector_results)
    assert all(detector.null_percentile is None for detector in report.detector_results)
    assert report.power_status == "insufficient"

    store = ensure_ir_artifact_store(FileSystemCAS(tmp_path / "joint-cas"))
    restored = load_shift_diagnostic_report(store, persist_shift_diagnostic_report(store, report))
    assert restored == report
    consumer = PredictionResultConsumerInput(
        prediction_result_id="prediction-1",
        prediction_result_payload={"predictions": [0.3]},
        shift_diagnostic_report=restored,
    )
    assert consumer.resulting_readiness() == "restricted"
    assert consumer.refuses_automated_action()
    gate = _shift_component({}, [{"shift_diagnostic_report": restored.model_dump(mode="json")}])
    assert gate.status == "blocked"

    forged = restored.model_dump(mode="json")
    for detector in forged["detector_results"]:
        if detector["detector_family"] == "mmd":
            detector["p_value"] = None
    with pytest.raises(ValidationError, match="multivariate shift must match"):
        ShiftDiagnosticReport.model_validate(forged)

    forged_verdict = restored.model_dump(mode="json")
    forged_verdict["global_verdict"] = "insufficient_power"
    with pytest.raises(ValidationError, match="global verdict must compose"):
        ShiftDiagnosticReport.model_validate(forged_verdict)

    forged_power = restored.model_dump(mode="json")
    forged_power["power_status"] = "sufficient"
    forged_power["calibration"]["power_summary"]["verified"] = True
    with pytest.raises(
        ValidationError, match="sufficient power requires a verified evidence bridge"
    ):
        ShiftDiagnosticReport.model_validate(forged_power)

    forged_calibration = restored.model_dump(mode="json")
    forged_calibration["detector_results"][0]["calibrated_threshold"] = 0.5
    with pytest.raises(ValidationError, match="calibrated detector fields require"):
        ShiftDiagnosticReport.model_validate(forged_calibration)

    same = build_shift_diagnostic_report(
        {
            **_base_metadata(),
            "reference_features": reference,
            "current_features": reference.copy(),
            "feature_types": ("numeric", "numeric"),
        },
        {"mmd_permutations": 39},
    )
    assert same.global_verdict == "insufficient_power"
    assert same.readiness_impact.resulting_readiness == "monitor"


def test_classifier_joint_signal_reaches_verdict_when_mmd_is_unavailable() -> None:
    pytest.importorskip("sklearn")
    rng = np.random.default_rng(197)
    # Small changes in many features combine into a strong separability signal.
    # Shared sentinels keep every current observation inside reference ranges.
    inner = rng.uniform(-1.0, 1.0, size=(198, 40))
    reference = np.vstack((np.full((1, 40), -4.0), np.full((1, 40), 4.0), inner))
    current = reference.copy()
    current[2:] += 0.15
    report = build_shift_diagnostic_report(
        {
            **_base_metadata(),
            "reference_features": reference,
            "current_features": current,
            "feature_types": ("numeric",) * 40,
        },
        {"mmd_permutations": 0},
    )
    mmd = next(item for item in report.detector_results if item.detector_family == "mmd")
    classifier = next(
        item for item in report.detector_results if item.detector_family == "classifier_two_sample"
    )
    assert mmd.p_value is None
    assert classifier.p_value is not None
    assert report.marginal_shift.severity_bucket in {"none", "low"}
    assert report.multivariate_shift is not None
    assert "leading_detector=classifier_two_sample" in report.multivariate_shift.notes
    assert report.multivariate_shift.status == "suspected"
    assert report.global_verdict == "multivariate_shift"
    assert report.readiness_impact.downgrade_level >= 1
    assert classifier.calibrated_threshold is classifier.null_percentile is None


def test_categorical_joint_detectors_run_without_claiming_calibrated_power() -> None:
    pytest.importorskip("sklearn")
    reference = np.array([["a"], ["a"], ["a"], ["b"]] * 20, dtype=object)
    current = np.array([["b"], ["b"], ["b"], ["a"]] * 20, dtype=object)
    report = build_shift_diagnostic_report(
        {
            **_base_metadata(),
            "reference_features": reference,
            "current_features": current,
            "feature_types": ("categorical",),
        },
        {"mmd_permutations": 19},
    )
    detectors = {
        detector.detector_family: detector
        for detector in report.detector_results
        if detector.detector_family in {"mmd", "classifier_two_sample"}
    }
    assert detectors["mmd"].p_value is not None
    assert detectors["classifier_two_sample"].p_value is not None
    assert report.machine_summary["mmd_coverage"]["permutations"] == 19
    assert report.machine_summary["mmd_coverage"]["permutations_requested"] == 19
    assert report.machine_summary["mmd_coverage"]["encoding"]["algorithm_version"] == (
        "pooled_unlabeled_identity_one_hot.v1"
    )
    assert report.multivariate_shift is not None
    assert report.multivariate_shift.status == "suspected"
    assert report.power_status == "insufficient"
    assert all(detector.calibrated_threshold is None for detector in report.detector_results)
    assert all(detector.null_percentile is None for detector in report.detector_results)


def test_pooled_categories_are_identity_preserving_and_invariant_to_window_relabeling() -> None:
    reference = np.array(
        [["a"], ["b"], [1], ["1"], [None], ["<missing>"], ["a "], [""]], dtype=object
    )
    current = np.array([["a"], ["b"], [1], ["1"], ["new-a"], ["new-b"], ["a "], [""]], dtype=object)
    data = ShiftDiagnosticInput(
        reference_features=reference,
        current_features=current,
        feature_types=("categorical",),
    )
    summary: dict[str, Any] = {}
    encoded_ref, encoded_cur = shift_module._encoded_matrix(data, encoding_summary=summary)
    assert not np.array_equal(encoded_ref[0], encoded_ref[1])  # Equal frequencies, distinct labels.
    assert not np.array_equal(encoded_ref[2], encoded_ref[3])  # Number 1 is not string "1".
    assert not np.array_equal(encoded_ref[4], encoded_ref[5])  # Missing is not a literal label.
    assert not np.array_equal(
        encoded_cur[4], encoded_cur[5]
    )  # Distinct unseen levels stay distinct.
    assert not np.array_equal(encoded_ref[0], encoded_ref[6])  # Whitespace is part of a label.
    assert not np.array_equal(encoded_ref[4], encoded_ref[7])  # Empty string is not missing.
    assert summary["categorical_features"][0]["current_only_levels"] == 2
    assert summary["categorical_features"][0]["reference_only_levels"] == 2

    combined = np.vstack([reference, current])
    order = np.random.default_rng(9).permutation(len(combined))
    relabeled = ShiftDiagnosticInput(
        reference_features=combined[order[: len(reference)]],
        current_features=combined[order[len(reference) :]],
        feature_types=("categorical",),
    )
    perm_ref, perm_cur = shift_module._encoded_matrix(relabeled)
    np.testing.assert_array_equal(
        np.vstack([perm_ref, perm_cur])[np.argsort(order)], np.vstack([encoded_ref, encoded_cur])
    )


def test_categorical_type_inference_sees_unknown_level_in_either_window() -> None:
    reference = np.array([[1], [2], [1], [2]], dtype=object)
    current = np.array([[1], [2], ["new"], ["new"]], dtype=object)
    forward = ShiftDiagnosticInput(reference_features=reference, current_features=current)
    reverse = ShiftDiagnosticInput(reference_features=current, current_features=reference)
    assert shift_module._infer_feature_types(forward) == ("categorical",)
    assert shift_module._infer_feature_types(reverse) == ("categorical",)
    summary: dict[str, Any] = {}
    encoded_ref, encoded_cur = shift_module._encoded_matrix(forward, encoding_summary=summary)
    assert not np.array_equal(encoded_ref[0], encoded_cur[2])
    assert summary["categorical_features"][0]["current_only_levels"] == 1


def test_typed_unknown_level_reaches_marginal_and_support_consumers() -> None:
    reference = np.array([[1], [2]] * 40, dtype=object)
    current = np.array([["1"], [2]] * 40, dtype=object)
    report = build_shift_diagnostic_report(
        {
            "reference_features": reference,
            "current_features": current,
            "feature_types": ("categorical",),
            "feature_names": ("program",),
        },
        {"mmd_permutations": 5},
    )
    assert report.machine_summary["support_overlap"]["out_of_support_fraction"] == 0.5
    assert (
        report.machine_summary["mmd_coverage"]["encoding"]["categorical_features"][0][
            "current_only_levels"
        ]
        == 1
    )
    assert report.marginal_shift.severity_bucket in {"moderate", "high", "severe"}
    assert report.readiness_impact.downgrade_level >= 1


def test_string_binary_levels_and_unseen_level_use_the_same_identity_encoding() -> None:
    reference = np.array([["yes"], ["no"]] * 40, dtype=object)
    current = np.array([["yes"], ["unknown"]] * 40, dtype=object)
    report = build_shift_diagnostic_report(
        {
            "reference_features": reference,
            "current_features": current,
            "feature_types": ("binary",),
        },
        {"mmd_permutations": 5},
    )
    encoding = report.machine_summary["mmd_coverage"]["encoding"]
    assert encoding["categorical_features"][0]["pooled_levels"] == 3
    assert encoding["categorical_features"][0]["current_only_levels"] == 1
    assert report.machine_summary["support_overlap"]["out_of_support_fraction"] == 0.5
    assert report.multivariate_shift is not None
    assert report.multivariate_shift.status == "suspected"
    assert report.power_status == "insufficient"


def test_support_joint_novelty_covers_more_than_five_categorical_features() -> None:
    reference = np.array([["a"] * 6, ["b"] * 6] * 40, dtype=object)
    current = reference.copy()
    current[:, 5] = np.where(current[:, 5] == "a", "b", "a")
    report = build_shift_diagnostic_report(
        {
            "reference_features": reference,
            "current_features": current,
            "feature_types": ("categorical",) * 6,
        },
        {"mmd_permutations": 5},
    )
    support = report.machine_summary["support_overlap"]
    assert support["out_of_support_fraction"] == 0.0
    assert support["rare_combination_rate"] == 1.0


@pytest.mark.parametrize("degrees", [1, 2, 3, 4, 17, 100, 1000])
def test_chi_square_fallback_matches_independent_scipy_reference(degrees: int) -> None:
    scipy_stats = pytest.importorskip("scipy.stats")
    for statistic in (0.01, float(degrees), 3.0 * degrees):
        assert shift_module._chi_square_survival(statistic, degrees) == pytest.approx(
            scipy_stats.chi2.sf(statistic, degrees), rel=1e-10, abs=1e-13
        )


def test_categorical_fallback_uses_actual_degrees_of_freedom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def without_scipy(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.split(".", maxsplit=1)[0] == "scipy":
            raise ModuleNotFoundError("scipy unavailable", name="scipy")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_scipy)
    reference = np.array(["a"] * 20 + ["b"] * 20 + ["c"] * 20 + ["d"] * 20)
    current = np.array(["a"] * 30 + ["b"] * 20 + ["c"] * 10 + ["d"] * 20)
    statistic, p_value, _ = shift_module._categorical_test(reference, current)
    x = statistic / 2.0
    expected = math.erfc(math.sqrt(x)) + 2.0 / math.sqrt(math.pi) * math.sqrt(x) * math.exp(-x)
    assert p_value == pytest.approx(expected, rel=1e-12)
    assert p_value != pytest.approx(math.exp(-x))


def test_high_cardinality_budget_refuses_before_allocating_dense_outputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = ShiftDiagnosticInput(
        reference_features=np.array([[f"r-{i}"] for i in range(10)], dtype=object),
        current_features=np.array([[f"c-{i}"] for i in range(10)], dtype=object),
        feature_types=("categorical",),
    )
    original_zeros = np.zeros
    allocated_matrices: list[tuple[int, ...]] = []

    def observe_zeros(shape: Any, *args: Any, **kwargs: Any) -> np.ndarray:
        if isinstance(shape, tuple) and len(shape) == 2:
            allocated_matrices.append(shape)
        return original_zeros(shape, *args, **kwargs)

    monkeypatch.setattr(shift_module.np, "zeros", observe_zeros)
    with pytest.raises(ValueError, match="encoded_matrix_exceeds_limit"):
        shift_module._encoded_matrix(data, max_encoded_bytes=20 * 8 * 20)
    assert allocated_matrices == []

    with pytest.raises(ValueError, match="encoded_matrix_exceeds_limit"):
        build_shift_diagnostic_report(
            data, {"max_encoded_bytes": 20 * 8 * 20, "mmd_permutations": 0}
        )
    assert (10, 21) not in allocated_matrices

    allocated_matrices.clear()
    summary: dict[str, Any] = {}
    reference, current = shift_module._encoded_matrix(
        data, max_encoded_bytes=20 * 8 * 21, encoding_summary=summary
    )
    assert reference.shape == current.shape == (10, 21)
    assert summary["combined_encoded_output_bytes"] == 20 * 8 * 21
    assert allocated_matrices == [(10, 21), (10, 21)]


def test_selected_mmd_encoding_matches_full_encoding_and_changes_capacity() -> None:
    reference = np.array([[1.0, "a"], [2.0, "b"], [np.nan, "a"], [4.0, None]], dtype=object)
    current = np.array([[4.0, "b"], [3.0, "c"], [5.0, "a"], [2.0, "b"]], dtype=object)
    data = ShiftDiagnosticInput(
        reference_features=reference,
        current_features=current,
        feature_types=("numeric", "categorical"),
    )
    ref_indices = np.array([3, 0])
    cur_indices = np.array([1, 2, 0])
    complete_ref, complete_cur = shift_module._encoded_matrix(data)
    selected_ref, selected_cur = shift_module._encoded_matrix(
        data,
        reference_indices=ref_indices,
        current_indices=cur_indices,
        max_encoded_bytes=complete_ref.shape[1] * 8 * (len(ref_indices) + len(cur_indices)),
    )
    np.testing.assert_allclose(selected_ref, complete_ref[ref_indices])
    np.testing.assert_allclose(selected_cur, complete_cur[cur_indices])
    with pytest.raises(ValueError, match="encoded_matrix_exceeds_limit"):
        shift_module._encoded_matrix(data, max_encoded_bytes=1)


def test_omitted_rare_group_does_not_prove_absence_of_joint_shift() -> None:
    n_rows = 257
    rng = np.random.default_rng(17)
    rng.choice(n_rows, size=256, replace=False)
    selected_current = rng.choice(n_rows, size=256, replace=False)
    rare_row = next(index for index in range(n_rows) if index not in selected_current)
    reference = np.zeros((n_rows, 1))
    current = reference.copy()
    current[rare_row, 0] = 9.0
    report = build_shift_diagnostic_report(
        {
            **_base_metadata(),
            "reference_features": reference,
            "current_features": current,
            "feature_types": ("numeric",),
        },
        params={"mmd_permutations": 0, "random_state": 17},
    )
    mmd = next(item for item in report.detector_results if item.detector_family == "mmd")
    assert mmd.effect_size == 0.0
    assert "sample_may_omit_rare_subgroups" in mmd.limitations
    assert report.global_verdict != "no_shift_detected"
    assert report.machine_summary["mmd_coverage"]["evaluated_current_rows"] == 256


def test_distance_kernel_matches_small_oracle_even_at_large_offsets() -> None:
    left = np.array([[1e12, 1e12], [1e12 + 1.0, 1e12 - 0.5]])
    right = np.array([[1e12 + 0.25, 1e12], [1e12 - 1.0, 1e12 + 2.0]])
    difference = left[:, None, :] - right[None, :, :]
    expected = np.sum(difference * difference, axis=2)
    np.testing.assert_allclose(
        shift_module._squared_distances(left, right), expected, rtol=0, atol=0
    )
    assert expected[0, 0] == 0.25**2


def test_mmd_kernel_matches_complete_small_oracle() -> None:
    rng = np.random.default_rng(19)
    reference = 1e9 + rng.normal(size=(6, 17))
    current = 1e9 + rng.normal(loc=0.3, size=(5, 17))
    combined = np.vstack([reference, current])
    difference = combined[:, None, :] - combined[None, :, :]
    distances = np.sum(difference * difference, axis=2)
    nonzero = distances[distances > 1e-12]
    bandwidth = float(np.median(nonzero)) if nonzero.size else 1.0
    kernel = np.exp(-distances / (2 * bandwidth))
    n = len(reference)
    expected = max(
        float(np.mean(kernel[:n, :n]) + np.mean(kernel[n:, n:]) - 2 * np.mean(kernel[:n, n:])),
        0.0,
    )
    assert shift_module._mmd2_biased(reference, current) == pytest.approx(expected, abs=1e-14)


def test_mmd_permutations_reuse_kernel_and_match_recomputation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reference = np.array([[0.0, 2.0], [1.0, 0.0], [2.0, 1.0], [4.0, 2.0]])
    current = np.array([[1.0, 3.0], [2.0, 0.0], [3.0, 2.0], [5.0, 0.0]])
    data = ShiftDiagnosticInput(
        reference_features=reference,
        current_features=current,
        feature_types=("numeric", "numeric"),
    )
    encoded_reference, encoded_current = shift_module._encoded_matrix(data)
    combined = np.vstack([encoded_reference, encoded_current])
    original = shift_module._mmd2_biased(encoded_reference, encoded_current)
    rng = np.random.default_rng(41)
    permutations = 5
    exceed = 1
    for _ in range(permutations):
        order = rng.permutation(len(combined))
        permuted = shift_module._mmd2_biased(combined[order[:4]], combined[order[4:]])
        exceed += int(permuted >= original)
    expected_p = exceed / (permutations + 1)
    calls = 0
    distances = shift_module._squared_distances

    def observe(left: np.ndarray, right: np.ndarray) -> np.ndarray:
        nonlocal calls
        calls += 1
        return distances(left, right)

    monkeypatch.setattr(shift_module, "_squared_distances", observe)
    _, detector, _ = shift_module._mmd_detector(
        data,
        shift_module._key(data, "mmd"),
        permutations=permutations,
        random_state=41,
        max_rows=None,
        max_encoded_bytes=None,
        max_pairwise_bytes=None,
    )
    assert detector.p_value == expected_p
    assert calls == 1


def test_categorical_mmd_permutations_match_reencoding_each_raw_partition() -> None:
    reference = np.array([["a"], ["a"], ["b"], ["b"], ["a"], ["b"]], dtype=object)
    current = np.array([["a"], ["c"], ["c"], ["d"], ["d"], ["c"]], dtype=object)
    data = ShiftDiagnosticInput(
        reference_features=reference,
        current_features=current,
        feature_types=("categorical",),
    )
    encoded_ref, encoded_cur = shift_module._encoded_matrix(data)
    observed = shift_module._mmd2_biased(encoded_ref, encoded_cur)
    raw = np.vstack([reference, current])
    rng = np.random.default_rng(41)
    exceed = 1
    for _ in range(19):
        order = rng.permutation(len(raw))
        permuted = ShiftDiagnosticInput(
            reference_features=raw[order[:6]],
            current_features=raw[order[6:]],
            feature_types=("categorical",),
        )
        perm_ref, perm_cur = shift_module._encoded_matrix(permuted)
        exceed += int(shift_module._mmd2_biased(perm_ref, perm_cur) >= observed)
    _, detector, coverage = shift_module._mmd_detector(
        data,
        shift_module._key(data, "mmd"),
        permutations=19,
        random_state=41,
        max_rows=None,
        max_encoded_bytes=None,
        max_pairwise_bytes=None,
    )
    assert detector.p_value == exceed / 20
    assert coverage["permutations"] == 19


def test_classifier_groups_one_hot_coefficients_to_the_original_feature() -> None:
    pytest.importorskip("sklearn")
    reference = np.array([[0.0, label] for label in ["a", "b"] * 40], dtype=object)
    current = np.array([[0.0, label] for label in ["c", "d"] * 40], dtype=object)
    report = build_shift_diagnostic_report(
        {
            "reference_features": reference,
            "current_features": current,
            "feature_types": ("numeric", "categorical"),
            "feature_names": ("constant", "program"),
        },
        {"mmd_permutations": 5},
    )
    detector = next(
        item for item in report.detector_results if item.detector_family == "classifier_two_sample"
    )
    assert detector.p_value is not None
    assert detector.implicated_features == ("program",)
    encoding = report.machine_summary["classifier_two_sample_evaluation"]["encoding"]
    assert encoding["categorical_features"][0]["current_only_levels"] == 2
    assert encoding["encoded_columns"] == 7
    assert "pooled_unlabeled_encoding_is_transductive" in detector.limitations
    assert report.power_status == "insufficient"


def test_numeric_input_shape_check_does_not_materialize_object_copy() -> None:
    matrix = np.ones((17, 19), dtype=np.float64)
    view = shift_module._as_2d_object(matrix, "features")
    assert np.shares_memory(view, matrix)
    assert view.dtype == matrix.dtype


def test_wide_mmd_encoding_materializes_only_selected_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    n_rows, n_features = 17, 80
    reference = np.arange(n_rows * n_features, dtype=float).reshape(n_rows, n_features)
    data = ShiftDiagnosticInput(
        reference_features=reference,
        current_features=reference.copy(),
        feature_types=("numeric",) * n_features,
    )
    original_zeros = np.zeros
    seen_shapes: list[tuple[int, ...]] = []

    def observe_zeros(shape: Any, *args: Any, **kwargs: Any) -> np.ndarray:
        if isinstance(shape, tuple) and len(shape) == 2:
            seen_shapes.append(shape)
        return original_zeros(shape, *args, **kwargs)

    monkeypatch.setattr(shift_module.np, "zeros", observe_zeros)
    reference_encoded, current_encoded = shift_module._encoded_matrix(
        data,
        reference_indices=np.array([0, 5, 8]),
        current_indices=np.array([1, 2, 3, 4]),
    )
    assert reference_encoded.shape == (3, 2 * n_features)
    assert current_encoded.shape == (4, 2 * n_features)
    assert seen_shapes == [(3, 2 * n_features), (4, 2 * n_features)]


@pytest.mark.parametrize(
    ("reference", "current", "feature_types"),
    [
        (
            np.array([0.1, np.nan, 0.2, 0.1], dtype=np.float32)[:, None],
            np.array([0.1, np.nan, 0.3, 0.1], dtype=np.float32)[:, None],
            ("categorical",),
        ),
        (
            np.array(["2020-01-01", "2020-01-02", "NaT", "2020-01-03"], dtype="datetime64[D]")[
                :, None
            ],
            np.array(["2020-01-01", "2020-01-04", "NaT", "2020-01-03"], dtype="datetime64[D]")[
                :, None
            ],
            None,
        ),
    ],
)
def test_column_processing_preserves_prior_object_scalar_semantics(
    reference: np.ndarray, current: np.ndarray, feature_types: tuple[str, ...] | None
) -> None:
    common = {**_base_metadata(), "feature_types": feature_types}
    native = build_shift_diagnostic_report(
        {**common, "reference_features": reference, "current_features": current},
        params={"mmd_permutations": 0},
    )
    old_form = build_shift_diagnostic_report(
        {
            **common,
            "reference_features": reference.astype(object),
            "current_features": current.astype(object),
        },
        params={"mmd_permutations": 0},
    )
    assert native.model_dump(mode="json") == old_form.model_dump(mode="json")


def test_mmd_pair_matrix_and_complete_classifier_have_distinct_caps() -> None:
    values = np.arange(12, dtype=float).reshape(6, 2)
    data = {"reference_features": values, "current_features": values.copy()}
    with pytest.raises(ValueError, match="mmd_distance_matrix_exceeds_limit"):
        build_shift_diagnostic_report(
            data,
            params={"mmd_max_rows": 4, "max_pairwise_bytes": 4 * 8 * 8 - 1},
        )
    with pytest.raises(ValueError, match="encoded_matrix_exceeds_limit"):
        build_shift_diagnostic_report(
            data,
            params={"mmd_max_rows": 4, "max_encoded_bytes": 10 * 2 * 2 * 8},
        )
    complete = build_shift_diagnostic_report(
        data,
        params={"mmd_max_rows": None, "mmd_permutations": 0},
    )
    assert complete.machine_summary["mmd_coverage"]["evaluated_reference_rows"] == 6


@pytest.mark.parametrize(("fraction", "holdout_rows"), [(0.25, 20), (0.5, 40)])
def test_classifier_p_value_uses_actual_holdout_counts(fraction: float, holdout_rows: int) -> None:
    pytest.importorskip("sklearn")
    rng = np.random.default_rng(55)
    reference = rng.normal(size=(80, 2))
    current = rng.normal(loc=0.35, size=(80, 2))
    report = build_shift_diagnostic_report(
        {"reference_features": reference, "current_features": current},
        params={"mmd_permutations": 1, "c2st_test_fraction": fraction},
    )
    scope = report.machine_summary["classifier_two_sample_evaluation"]
    classifier = next(
        item for item in report.detector_results if item.detector_family == "classifier_two_sample"
    )
    assert scope["holdout_reference_rows"] == scope["holdout_current_rows"] == holdout_rows
    assert scope["requested_test_fraction"] == fraction
    assert scope["density_ratio_origin"] == "classifier_fit"
    assert classifier.statistic is not None
    standard_error = math.sqrt((2 * holdout_rows + 1) / (12 * holdout_rows**2))
    expected = math.erfc(abs(classifier.statistic - 0.5) / standard_error / math.sqrt(2))
    assert classifier.p_value == pytest.approx(expected, abs=1e-12)
    assert "density_ratio_predictions_include_classifier_training_rows" in classifier.limitations


@pytest.mark.parametrize("invalid", [0.0, 1.0, -0.2, True, float("nan"), "0.3"])
def test_invalid_classifier_holdout_fraction_is_refused(invalid: Any) -> None:
    values = np.zeros((4, 1))
    with pytest.raises(ValueError, match="c2st_test_fraction must be"):
        build_shift_diagnostic_report(
            {"reference_features": values, "current_features": values},
            params={"c2st_test_fraction": invalid},
        )


def test_zero_permutations_do_not_claim_a_calibrated_no_shift() -> None:
    values = np.zeros((100, 1))
    report = build_shift_diagnostic_report(
        {"reference_features": values, "current_features": values},
        params={"mmd_permutations": 0},
    )
    mmd = next(item for item in report.detector_results if item.detector_family == "mmd")
    assert mmd.p_value is None
    assert mmd.null_percentile is None
    assert mmd.calibrated_threshold is None
    assert "mmd_no_permutation_calibration" in report.limitations
    assert report.global_verdict == "insufficient_power"
    assert report.readiness_impact.resulting_readiness == "monitor"


def test_large_sample_and_declared_library_do_not_establish_power_at_consumer() -> None:
    values = np.zeros((100, 1))
    report = build_shift_diagnostic_report(
        {
            "reference_features": values,
            "current_features": values.copy(),
            "prediction_result_id": "prediction-1",
            "calibration_version": "self-declared-library",
            "metadata": {"power_status": "sufficient", "verified": True},
        },
        params={"mmd_permutations": 3, "mmd_max_rows": None},
    )
    assert report.machine_summary["mmd_coverage"]["selection"] == "all_rows"
    assert report.calibration.power_summary["sample_count_heuristic_passes"] is True
    assert report.calibration.power_summary["power_evidence_status"] == "not_established"
    assert report.calibration.power_summary["threshold_evidence_status"] == "not_established"
    assert report.global_verdict == "insufficient_power"
    assert report.power_status == "insufficient"
    assert all(detector.calibrated_threshold is None for detector in report.detector_results)
    assert any(
        any(item.startswith("uncalibrated_heuristic_threshold=") for item in detector.limitations)
        for detector in report.detector_results
    )
    assert all(
        component.power is None
        for component in (
            report.schema_shift,
            report.marginal_shift,
            report.support_shift,
            report.label_prior_shift,
            report.concept_shift,
            report.prediction_output_shift,
        )
    )
    consumer = PredictionResultConsumerInput(
        prediction_result_id="prediction-1",
        prediction_result_payload={"predictions": [0.3]},
        shift_diagnostic_report=report,
    )
    assert consumer.resulting_readiness() == "monitor"
    high_stakes = consumer.model_copy(update={"high_stakes": True})
    assert high_stakes.resulting_readiness() == "restricted"
    assert high_stakes.refuses_automated_action() is True


@pytest.mark.parametrize("invalid", [-1, True, 1.5, "5"])
def test_invalid_mmd_permutation_count_is_not_silently_clamped(invalid: Any) -> None:
    values = np.zeros((4, 1))
    with pytest.raises(ValueError, match="mmd_permutations must be"):
        build_shift_diagnostic_report(
            {"reference_features": values, "current_features": values},
            params={"mmd_permutations": invalid},
        )


@pytest.mark.parametrize("invalid", [0, -1, True, 1.5, "4"])
def test_mmd_limits_reject_invalid_values_without_clamping(invalid: Any) -> None:
    values = np.zeros((4, 1))
    with pytest.raises(ValueError, match="mmd_max_rows must be"):
        build_shift_diagnostic_report(
            {"reference_features": values, "current_features": values},
            params={"mmd_max_rows": invalid},
        )


def _base_metadata() -> dict[str, str]:
    return {
        "model_id": "benefit-risk-model",
        "model_version": "2026.04",
        "current_window_start": "2026-04-01",
        "current_window_end": "2026-04-30",
        "generated_at": "2026-04-26T00:00:00Z",
    }


def test_shift_diagnostic_method_builds_readiness_report() -> None:
    ensure_ml_methods_registered()
    registry = MethodRegistry.get_instance()
    dispatcher = MethodDispatcher.get_instance()
    method_cls = registry.get("ml.diagnostics.shift_diagnostic@2.0.0")
    with pytest.raises(MethodNotFoundError):
        registry.get("ml.diagnostics.shift_diagnostic@1.0.0")

    rng = np.random.default_rng(101)
    reference = np.column_stack(
        [
            rng.normal(size=220),
            rng.choice(["legacy", "standard"], size=220, p=[0.70, 0.30]),
        ]
    ).astype(object)
    current = np.column_stack(
        [
            rng.normal(loc=0.85, size=210),
            rng.choice(["standard", "new-code"], size=210, p=[0.55, 0.45]),
        ]
    ).astype(object)
    ref_predictions = 1.0 / (1.0 + np.exp(-np.asarray(reference[:, 0], dtype=float)))
    cur_predictions = 1.0 / (1.0 + np.exp(-np.asarray(current[:, 0], dtype=float)))

    result = dispatcher.dispatch(
        method_class=method_cls,
        signature=method_cls.signature,
        state={
            **_base_metadata(),
            "reference_features": reference,
            "current_features": current,
            "feature_names": ("income", "program_code"),
            "feature_types": ("numeric", "categorical"),
            "reference_predictions": ref_predictions,
            "current_predictions": cur_predictions,
            "metadata": {"feature_importances": {"income": 1.0, "program_code": 0.4}},
        },
        params={"mmd_permutations": 5, "random_state": 9, "mmd_max_rows": 64},
        seed=9,
    )

    report = result.output["shift_diagnostic_report"]
    assert report.schema_version == "foundry.shift_diagnostic.v2"
    assert report.concept_shift.status == "unassessable_until_labels"
    assert report.global_verdict in {"marginal_shift", "support_shift", "mixed_shift"}
    assert report.readiness_impact.downgrade_level >= 1
    assert report.feature_diagnostics
    assert report.machine_summary["mmd_coverage"]["evaluated_reference_rows"] == 64
    assert {
        parameter.name
        for parameter in method_cls.signature.parameters
        if parameter.is_static
        and parameter.name
        in {"mmd_max_rows", "max_encoded_bytes", "max_pairwise_bytes", "c2st_test_fraction"}
    } == {"mmd_max_rows", "max_encoded_bytes", "max_pairwise_bytes", "c2st_test_fraction"}
    assert "concept_shift_unassessable_without_labels_or_validated_proxy" in report.limitations


def test_loss_difference_is_suspected_without_bound_model_and_reweighting() -> None:
    rng = np.random.default_rng(202)
    reference = rng.normal(size=(260, 3))
    current = rng.normal(size=(260, 3))
    reference_target = (reference[:, 0] > 0.0).astype(float)
    current_target = (current[:, 0] > 0.0).astype(float)
    reference_predictions = np.where(reference_target == 1.0, 0.90, 0.10)
    current_predictions = np.full(current.shape[0], 0.50)

    report = build_shift_diagnostic_report(
        {
            **_base_metadata(),
            "reference_features": reference,
            "current_features": current,
            "feature_names": ("x0", "x1", "x2"),
            "reference_predictions": reference_predictions,
            "current_predictions": current_predictions,
            "reference_target": reference_target,
            "current_target": current_target,
            "label_availability": "delayed",
            "label_lag_days": 45,
        },
        params={"mmd_permutations": 5, "random_state": 7},
    )

    assert report.concept_shift.status == "suspected"
    assert report.readiness_impact.resulting_readiness in {"restricted", "blocked"}
    assert report.readiness_impact.downgrade_level >= 2
    assert (
        "concept_confirmation_requires_bound_model_and_verified_reweighting"
        in report.concept_shift.notes
    )
    consumer = PredictionResultConsumerInput(
        prediction_result_id="test",
        prediction_result_payload={},
        shift_diagnostic_report=report,
    )
    assert consumer.refuses_automated_action() is True
    assert any(
        detector.detector_name == "delayed_label_reweighted_loss"
        for detector in report.detector_results
    )


def test_sparse_survey_no_shift_reports_insufficient_power_not_silent_green() -> None:
    rng = np.random.default_rng(303)
    reference = rng.normal(size=(32, 2))
    current = reference.copy()

    report = build_shift_diagnostic_report(
        {
            **_base_metadata(),
            "reference_features": reference,
            "current_features": current,
            "modality": "sparse_survey",
        },
        params={"mmd_permutations": 3, "random_state": 11},
    )

    assert report.global_verdict == "insufficient_power"
    assert report.power_status == "insufficient"
    assert report.readiness_impact.resulting_readiness == "monitor"
    assert "statistical_power_not_established_for_declared_regime" in report.limitations


def test_four_reference_comparisons_are_executable_and_labeled() -> None:
    rng = np.random.default_rng(404)
    reference = rng.normal(size=(140, 2))
    current = rng.normal(loc=0.15, size=(140, 2))
    windows = {
        "training_vs_current": {"features": reference, "reference_id": "train-2025"},
        "validation_vs_current": {"features": reference + 0.01, "reference_id": "valid-2025"},
        "stable_recent_vs_current": {"features": current - 0.02, "reference_id": "stable-2026"},
        "seasonal_historical_vs_current": {
            "features": reference + 0.02,
            "reference_id": "seasonal-2025-04",
        },
    }
    data = ShiftDiagnosticInput(
        **_base_metadata(),
        reference_features=reference,
        current_features=current,
        reference_windows=windows,
    )

    reports = build_shift_reference_comparison_reports(
        data,
        params={"mmd_permutations": 3, "random_state": 13},
    )

    assert len(reports) == 4
    assert {report.calibration.reference_comparison_type for report in reports} == set(windows)
    assert all(report.calibration.power_summary for report in reports)


def test_schema_break_maps_to_blocked_readiness() -> None:
    rng = np.random.default_rng(505)
    reference = rng.normal(size=(120, 2))
    current = rng.normal(size=(120, 2))

    report = build_shift_diagnostic_report(
        {
            **_base_metadata(),
            "reference_features": reference,
            "current_features": current,
            "feature_names": ("age", "income"),
            "reference_schema": {
                "fields": ("age", "income"),
                "types": {"age": "int", "income": "amount"},
            },
            "current_schema": {
                "fields": ("age", "income"),
                "types": {"age": "int", "income": "percent"},
            },
        },
        params={"mmd_permutations": 3, "random_state": 15},
    )

    assert report.global_verdict == "schema_shift"
    assert report.schema_shift.severity_bucket == "severe"
    assert report.readiness_impact.resulting_readiness == "blocked"


def test_shift_diagnostic_optional_dependencies_fall_back_when_imports_are_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ShiftDiagnosticEstimator.runtime_stack == ("numpy", "scipy", "scikit-learn")
    assert ShiftDiagnosticEstimator.metadata.required_deps == ("numpy",)
    assert ShiftDiagnosticEstimator.metadata.optional_deps == ("scipy", "scikit-learn")

    attempted: set[str] = set()
    real_import = builtins.__import__

    def import_without_optional_backends(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        package = name.split(".", maxsplit=1)[0]
        if package in {"scipy", "sklearn"}:
            attempted.add(package)
            raise ModuleNotFoundError(f"No module named {package!r}", name=package)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", import_without_optional_backends)
    rng = np.random.default_rng(606)
    reference = np.column_stack(
        [
            rng.normal(size=96),
            rng.choice(["legacy", "standard"], size=96, p=[0.7, 0.3]),
        ]
    ).astype(object)
    current = np.column_stack(
        [
            rng.normal(loc=0.8, size=96),
            rng.choice(["standard", "new-code"], size=96, p=[0.55, 0.45]),
        ]
    ).astype(object)

    report = build_shift_diagnostic_report(
        {
            **_base_metadata(),
            "reference_features": reference,
            "current_features": current,
            "feature_names": ("income", "program_code"),
            "feature_types": ("numeric", "categorical"),
        },
        params={"mmd_permutations": 3, "random_state": 19},
    )

    assert attempted == {"scipy", "sklearn"}
    assert report.schema_version == "foundry.shift_diagnostic.v2"
    assert report.feature_diagnostics
    classifier = next(
        item for item in report.detector_results if item.detector_family == "classifier_two_sample"
    )
    assert classifier.statistic is None
    assert classifier.p_value is None
    assert "classifier_two_sample_backend_unavailable_or_failed" in report.limitations
    assert report.machine_summary["classifier_two_sample_auc"] is None


def test_encoded_category_collisions_do_not_supply_fake_density_ratios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def without_sklearn(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.split(".", maxsplit=1)[0] == "sklearn":
            raise ModuleNotFoundError("sklearn unavailable", name="sklearn")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_sklearn)
    reference = np.array(["a", "b", "a", "b"] * 30, dtype=object)[:, None]
    current = np.array(["b", "a", "b", "a"] * 30, dtype=object)[:, None]
    report = build_shift_diagnostic_report(
        {
            "reference_features": reference,
            "current_features": current,
            "feature_types": ("categorical",),
            "reference_predictions": np.full(120, 0.9),
            "current_predictions": np.full(120, 0.1),
            "reference_target": np.ones(120),
            "current_target": np.ones(120),
            "label_availability": "current",
        },
        params={"mmd_permutations": 1},
    )
    assert report.machine_summary["classifier_two_sample_auc"] is None
    assert report.concept_shift.status == "insufficient_power"
    assert "concept_shift_requires_valid_reference_density_ratio" in report.concept_shift.notes
    assert not any(
        item.detector_name == "delayed_label_reweighted_loss" for item in report.detector_results
    )
