"""Keep trusted frame capacity across candidate persistence and Trinity handoff."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry._internal.quickstart import build_trivial_trinity_bundle
from polisyos.ir.governance.problem_frame import ProblemFrame, ProblemFrameCapacity
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    load_policy_candidate_schema,
    persist_policy_candidate_schema,
    persist_policy_candidate_trinity_bundle,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration


def test_candidate_and_trinity_require_the_selected_frame_profile(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    profile = ProblemFrameCapacity(profile_id="broad", version="1", max_kpis=31)
    other = profile.model_copy(update={"profile_id": "other"})
    frame = ProblemFrame.model_validate(
        {
            "schema_version": "1.1",
            "problem_id": "case",
            "domain": "custom",
            "capacity_profile": profile.model_dump(),
            "kpis": [
                {"kpi_id": f"k{i}", "metric_id": f"metric{i}", "direction": "maximize"}
                for i in range(31)
            ],
        },
        context={"problem_frame_capacity": profile},
    )
    bundle = build_trivial_trinity_bundle("sha256:" + "0" * 64)
    base = PolicyCandidateSchema.from_trinity_bundle(bundle, candidate_id="capacity_candidate")
    data = base.model_dump(mode="python")
    data["trinity_bundle"]["problem_frame"] = frame.model_dump(mode="python")
    candidate = PolicyCandidateSchema.model_validate(
        data, context={"problem_frame_capacity": profile}
    )

    with pytest.raises(ValueError, match="not authorized"):
        persist_policy_candidate_schema(store, candidate, return_selected_profile=True)
    with pytest.raises(ValueError, match="not authorized"):
        persist_policy_candidate_schema(
            store, candidate, return_selected_profile=True, problem_frame_capacity=other
        )
    ref = persist_policy_candidate_schema(
        store, candidate, return_selected_profile=True, problem_frame_capacity=profile
    )
    with pytest.raises(ValueError, match="not authorized"):
        load_policy_candidate_schema(store, ref)
    with pytest.raises(ValueError, match="not authorized"):
        load_policy_candidate_schema(store, ref, problem_frame_capacity=other)
    assert (
        len(
            load_policy_candidate_schema(
                store, ref, problem_frame_capacity=profile
            ).trinity_bundle.problem_frame.kpis
        )
        == 31
    )
    with pytest.raises(ValueError, match="not authorized"):
        persist_policy_candidate_trinity_bundle(store, ref)
    trinity_ref = persist_policy_candidate_trinity_bundle(
        store, ref, problem_frame_capacity=profile
    )
    with pytest.raises(ValueError, match="IR owner admission"):
        load_trinity_bundle_artifact(store, trinity_ref)
    with pytest.raises(ValueError, match="IR owner admission"):
        load_trinity_bundle_artifact(store, trinity_ref, problem_frame_capacity=other)
    reopened = load_trinity_bundle_artifact(store, trinity_ref, problem_frame_capacity=profile)
    assert len(reopened.problem_frame.kpis) == 31
    assert reopened.problem_frame.kpis[-1].kpi_id == "k30"
