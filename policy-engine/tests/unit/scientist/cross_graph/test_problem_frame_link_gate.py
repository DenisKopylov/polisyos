"""A readable historical frame cannot confer evidence for a missing KPI link."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.cross_graph.compiler import (
    CrossGraphEvidenceCompiler,
    CrossGraphEvidenceConfig,
    extract_evidence_needs,
)


def _bundle(refs: list[str], *, include_kpi: bool) -> TrinityBundle:
    return TrinityBundle.model_validate(
        {
            "schema_version": "1.0",
            "problem_frame": {
                "problem_id": "case",
                "domain": "custom",
                "objectives": [
                    {
                        "objective_id": "goal",
                        "metric_id": "metric",
                        "direction": "maximize",
                        "kpi_refs": refs,
                    }
                ],
                "kpis": (
                    [{"kpi_id": "k", "metric_id": "metric", "direction": "maximize"}]
                    if include_kpi
                    else []
                ),
            },
            "policy_spec": {"policy_id": "policy"},
            "model_spec": {"model_id": "model", "data_snapshot_ref": "sha256:" + "0" * 64},
        }
    )


def test_missing_and_duplicate_legacy_kpi_links_block_the_real_consumer() -> None:
    compiler = CrossGraphEvidenceCompiler(CrossGraphEvidenceConfig())
    missing = compiler.compile(_bundle(["k"], include_kpi=False))
    affected = next(
        item for item in missing.needs if item.need.source_path == "problem_frame.objectives[0]"
    )
    assert "problem_frame_objective_kpi_links_unresolved" in affected.blocking_reasons
    assert affected.requires_expert_review
    assert affected.need.need_id in missing.summary.blocking_need_ids
    assert any(
        item.code == "cross_graph.problem_frame.objective_kpi_links_unresolved"
        and item.details["missing_kpi_ids"] == ["k"]
        for item in missing.diagnostics
    )

    duplicate = compiler.compile(_bundle(["k", "k"], include_kpi=True))
    assert any(
        item.code == "cross_graph.problem_frame.objective_kpi_links_unresolved"
        and item.details["duplicate_kpi_ids"] == ["k"]
        for item in duplicate.diagnostics
    )

    repaired = compiler.compile(_bundle(["k"], include_kpi=True))
    restored = next(
        item for item in repaired.needs if item.need.source_path == "problem_frame.objectives[0]"
    )
    assert "problem_frame_objective_kpi_links_unresolved" not in restored.blocking_reasons
    assert not any(
        item.code == "cross_graph.problem_frame.objective_kpi_links_unresolved"
        for item in repaired.diagnostics
    )


def test_legacy_normative_duplicate_refs_are_blocked_until_repaired() -> None:
    payload = _bundle([], include_kpi=False).model_dump(mode="json")
    frame = payload["problem_frame"]
    frame["hard_constraints"] = [{"constraint_id": "c", "value": 1}]
    frame["stakeholders"] = [{"stakeholder_id": "s", "entity_type": "agent"}]
    frame["normative_frame"] = {
        "hard_constraint_refs": ["c", "c"],
        "stakeholder_bindings": [
            {
                "binding_id": "b",
                "stakeholder_id": "s",
                "channel": "simulation_metric",
                "outcome_key": "m",
            }
        ],
        "utility_terms": [{"term_id": "t", "stakeholder_id": "s", "binding_refs": ["b", "b"]}],
    }
    compiler = CrossGraphEvidenceCompiler(CrossGraphEvidenceConfig())
    report = compiler.compile(TrinityBundle.model_validate(payload))
    assert report.summary.status == "warning"
    assert report.needs and all(
        "problem_frame_normative_refs_repeated" in item.blocking_reasons for item in report.needs
    )
    assert any(
        item.code == "cross_graph.problem_frame.normative_refs_repeated"
        and item.details["duplicate_hard_constraint_refs"] == ["c"]
        and item.details["duplicate_utility_binding_refs"] == {"t": ["b"]}
        for item in report.diagnostics
    )
    frame["normative_frame"]["hard_constraint_refs"] = ["c"]
    frame["normative_frame"]["utility_terms"][0]["binding_refs"] = ["b"]
    repaired = compiler.compile(TrinityBundle.model_validate(payload))
    assert all(
        "problem_frame_normative_refs_repeated" not in item.blocking_reasons
        for item in repaired.needs
    )


def test_mutated_in_memory_frame_is_read_again_at_both_consumers() -> None:
    bundle = _bundle(["k"], include_kpi=True)
    assert extract_evidence_needs(bundle)
    bundle.problem_frame.kpis.append(bundle.problem_frame.kpis[0])
    with pytest.raises(ValidationError, match="kpi_id"):
        extract_evidence_needs(bundle)
    with pytest.raises(ValidationError, match="kpi_id"):
        CrossGraphEvidenceCompiler(CrossGraphEvidenceConfig()).compile(bundle)
