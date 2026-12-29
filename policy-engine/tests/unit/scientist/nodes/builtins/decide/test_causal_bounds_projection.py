"""Decision-packet readback of persisted population and selection bounds."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef, ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.ir.analytics.partial_identification import (
    BoundMethod,
    BoundsBundle,
    BoundsMethodSummary,
    persist_bounds_bundle,
)
from polisyos.scientist.nodes.builtins.decide.decision_packet.causal_sections import (
    _build_causal_section,
)
from polisyos.scientist.nodes.builtins.state_keys import ARTIFACT_BOUNDS_BUNDLE_REF
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState


@pytest.mark.parametrize(
    ("display_label", "assumptions", "population_interval_available"),
    [
        ("IV Bounds", [], True),
        ("Lee Selection Bounds", [], False),
        ("Retained IV Bounds", ["monotone_selection"], False),
    ],
)
def test_decision_packet_projects_only_uncontaminated_population_bounds(
    tmp_path: Path,
    display_label: str,
    assumptions: list[str],
    population_interval_available: bool,
) -> None:
    store = FileSystemCAS(tmp_path)
    registry = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry, run_id="R_bounds_readback")
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
    bounds_ref = persist_bounds_bundle(
        ensure_ir_artifact_store(store),
        BoundsBundle(
            lower_bound=0.2,
            upper_bound=0.4,
            consensus_lower=0.2,
            consensus_upper=0.4,
            sharpness_status="sharp",
            warnings=["retained_assumption"],
            method_summaries=[
                BoundsMethodSummary(
                    method=BoundMethod.MANSKI,
                    lower_bound=-0.2,
                    upper_bound=0.8,
                    bound_width=1.0,
                ),
                BoundsMethodSummary(
                    method=BoundMethod.IV_BOUNDS,
                    display_label=display_label,
                    assumptions_used=assumptions,
                    lower_bound=0.2,
                    upper_bound=0.4,
                    bound_width=0.2,
                ),
            ],
        ),
    )
    state = ExperimentState(
        run_id="R_bounds_readback",
        artifacts_index={
            ARTIFACT_BOUNDS_BUNDLE_REF: ArtifactRef.model_validate(
                bounds_ref.model_dump(mode="json")
            ),
        },
    )
    packet: dict[str, object] = {}

    causal = _build_causal_section(ctx, state, state.artifacts_index, packet_payload=packet)

    assert causal is not None
    assert causal["bounds_ref"] == str(bounds_ref.artifact_id)
    assert "bounds_parse_warning" not in causal
    if population_interval_available:
        assert causal["bounds_interval"] == [0.2, 0.4]
        assert causal["bounds_sharpness_status"] == "sharp"
        assert causal["bounds_warning_codes"] == ["retained_assumption"]
        assert "degraded_paths" not in packet
    else:
        assert causal["bounds_interval"] is None
        assert causal["bounds_sharpness_status"] == "unknown"
        assert causal["bounds_warning_codes"] == [
            "retained_assumption",
            "population_bounds_interval_unavailable",
        ]
        degraded = packet["degraded_paths"]
        assert isinstance(degraded, list)
        assert [item["reason"] for item in degraded] == ["population_bounds_interval_unavailable"]
