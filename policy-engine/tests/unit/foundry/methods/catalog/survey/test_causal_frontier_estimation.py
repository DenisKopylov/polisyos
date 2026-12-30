from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.catalog.survey.causal_frontier_io import (
    build_causal_frontier_state_from_frames,
    build_causal_frontier_state_from_records,
)
from polisyos.foundry.methods.catalog.survey.protocols import SAEResult
from polisyos.ir.analytics.dependence_structure import load_dependence_structure

_SPILLOVER = (0.0, 0.1, 0.8, 0.2, 0.3, 0.9, 0.4, 0.65)


def _method_or_skip(registry, fqn):
    return registry.get(fqn)


def _chain_graph(n_areas: int) -> dict[str, object]:
    weights = np.zeros((n_areas, n_areas), dtype=float)
    for idx in range(n_areas - 1):
        weights[idx, idx + 1] = 1.0
        weights[idx + 1, idx] = 1.0
    return {
        "graph_id": "policy_chain",
        "family": "CAR",
        "W": weights.tolist(),
        "metadata": {"role": "spatial"},
    }


def _frontier_state() -> dict[str, object]:
    n_areas = 8
    area_ids = [f"area_{idx}" for idx in range(n_areas)]
    return {
        "y_direct": np.array([0.8, 1.0, 1.2, 1.4, 2.8, 3.0, 3.2, 3.4], dtype=float),
        "X": np.ones((n_areas, 1), dtype=float),
        "sampling_var": np.full(n_areas, 0.15, dtype=float),
        "policy_indicator": np.array([0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0], dtype=float),
        "graph": _chain_graph(n_areas),
        "frontier_edges": [("area_3", "area_4", True)],
        "area_ids": area_ids,
    }


def _frontier_bundle_rows() -> dict[str, list[dict[str, Any]]]:
    areas = []
    exposure = []
    for index, value in enumerate(_SPILLOVER):
        area_id = f"area_{index}"
        policy = float(index >= 4)
        areas.append(
            {
                "area_id": area_id,
                "direct_estimate": 1.0 + 1.5 * policy + 2.0 * value,
                "direct_variance": 0.15,
                "policy_indicator": policy,
            }
        )
        exposure.append({"area_id": area_id, "spillover_exposure": value})
    edges = [
        {
            "src_area_id": f"area_{index}",
            "dst_area_id": f"area_{index + 1}",
            "frontier_flag": index == 3,
        }
        for index in range(len(areas) - 1)
    ]
    return {"areas": areas, "edges": edges, "exposure": exposure}


class TestCausalFrontierFayHerriot:
    def test_registered(self, isolated_registry) -> None:
        method = _method_or_skip(
            isolated_registry, "survey.estimation.causal_frontier_fay_herriot@1.0.0"
        )
        assert method is not None

    def test_boundary_cut_exposes_positive_leakage(self, isolated_registry) -> None:
        method = _method_or_skip(
            isolated_registry, "survey.estimation.causal_frontier_fay_herriot@1.0.0"
        )
        result = method.pure_step(
            _frontier_state(),
            {"lambda_spatial": 25.0, "component_ridge": 1e-4},
        )["result"]

        assert isinstance(result, SAEResult)
        diagnostics = result.statistics["diagnostics"]
        assert diagnostics["blr"] > 0.0
        assert result.statistics["tau"] > result.statistics["baseline_unrestricted"]["tau"]
        assert diagnostics["frontier_edges_active"] == 1
        assert diagnostics["component_count"] == 2
        assert result.statistics["component_ids"] == [0, 0, 0, 0, 1, 1, 1, 1]
        assert result.statistics["borrow_strength_neighbors"] == [1, 2, 2, 1, 1, 2, 2, 1]

    def test_supports_named_frontier_edges_and_persists_artifacts(
        self, isolated_registry, tmp_path
    ) -> None:
        method = _method_or_skip(
            isolated_registry, "survey.estimation.causal_frontier_fay_herriot@1.0.0"
        )
        store = FileSystemCAS(tmp_path / "cas")
        result = method.pure_step(
            _frontier_state(),
            {
                "lambda_spatial": 20.0,
                "component_ridge": 1e-4,
                "artifact_store": store,
            },
        )["result"]

        assert result.dependence_ref is not None
        assert result.quality_certificate_ref is not None
        loaded = load_dependence_structure(_ensure_ir_artifact_store(store), result.dependence_ref)
        assert loaded.regime == "areal"
        assert loaded.source_method == "survey.estimation.causal_frontier_fay_herriot"

    def test_spillover_exposure_is_carried_through_when_present(self, isolated_registry) -> None:
        method = _method_or_skip(
            isolated_registry, "survey.estimation.causal_frontier_fay_herriot@1.0.0"
        )
        state = _frontier_state()
        state["spillover_exposure"] = np.array(
            [0.0, 0.2, 0.4, 0.8, 0.8, 0.4, 0.2, 0.0], dtype=float
        )
        result = method.pure_step(
            state,
            {"lambda_spatial": 10.0, "component_ridge": 1e-4},
        )["result"]

        assert result.statistics["spillover_gamma"] is not None
        assert result.statistics["diagnostics"]["spillover_term_included"] is True

    @pytest.mark.parametrize("include_spillover", [True, False])
    def test_bundle_exposure_aligns_by_area_before_estimation(
        self, isolated_registry, include_spillover: bool
    ) -> None:
        rows = _frontier_bundle_rows()
        exposure = list(reversed(rows["exposure"])) if include_spillover else None
        state, metadata = build_causal_frontier_state_from_records(
            areas=rows["areas"], edges=rows["edges"], exposure=exposure
        )
        method = _method_or_skip(
            isolated_registry, "survey.estimation.causal_frontier_fay_herriot@1.0.0"
        )
        result = method.pure_step(state, {"lambda_spatial": 10.0, "component_ridge": 1e-4})[
            "result"
        ]

        assert metadata["spillover_term_included"] is include_spillover
        assert result.statistics["diagnostics"]["spillover_term_included"] is include_spillover
        if include_spillover:
            np.testing.assert_array_equal(state["spillover_exposure"], _SPILLOVER)
            assert result.statistics["spillover_gamma"] == pytest.approx(2.0, abs=1e-4)
        else:
            assert "spillover_exposure" not in state
            assert result.statistics["spillover_gamma"] is None


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("missing", "missing=1, unknown=0"),
        ("unknown", "missing=1, unknown=1"),
        ("duplicate", r"exposure\.area_id must be unique"),
        ("missing_id", r"exposure\.area_id must be present"),
        ("null", r"exposure\.spillover_exposure must be finite"),
        ("nonfinite", r"exposure\.spillover_exposure must be finite"),
    ],
)
def test_bundle_rejects_invalid_supplied_spillover(case: str, error: str) -> None:
    rows = _frontier_bundle_rows()
    exposure = rows["exposure"]
    if case == "missing":
        exposure.pop(0)
    elif case == "unknown":
        exposure[0]["area_id"] = "unknown"
    elif case == "duplicate":
        exposure.append({"area_id": exposure[0]["area_id"], "spillover_exposure": 3.0})
    elif case == "missing_id":
        exposure[0]["area_id"] = None
    elif case == "null":
        exposure[0]["spillover_exposure"] = None
    else:
        exposure[0]["spillover_exposure"] = np.inf

    with pytest.raises(ValueError, match=error):
        build_causal_frontier_state_from_records(**rows)


def test_bundle_rejects_empty_table_with_declared_spillover() -> None:
    rows = _frontier_bundle_rows()
    with pytest.raises(ValueError, match="missing=8, unknown=0"):
        build_causal_frontier_state_from_frames(
            areas=pd.DataFrame(rows["areas"]),
            edges=pd.DataFrame(rows["edges"]),
            exposure=pd.DataFrame(columns=["area_id", "spillover_exposure"]),
            metadata={},
            covariate_columns=None,
            add_intercept=True,
        )
