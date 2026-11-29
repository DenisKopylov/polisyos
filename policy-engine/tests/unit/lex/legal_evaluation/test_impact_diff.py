"""Exercise input binding and persisted Lex comparison through real consumers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.canon import from_canonical_bytes
from polisyos.core.contracts import ComplianceIssue, IssueSeverity
from polisyos.ir.loading.norm_pack import NormPack, NormRule, RuleType
from polisyos.lex.legal_evaluation.impact_diff import (
    ComplianceDelta,
    ComplianceTransition,
    NormImpactAnalyzer,
    NormImpactReport,
    load_norm_impact_report,
)
from polisyos.lex.normpack.diff import NormDiff
from polisyos.lex.simulator.cli import render_impact_markdown
from tools.ops_runners.runtime_cli import main


def _pack(pack_id: str, threshold: int) -> NormPack:
    return NormPack(
        pack_id=pack_id,
        jurisdiction="ua",
        norms=[
            NormRule(
                norm_id="n.income",
                description="Income floor",
                rule_type=RuleType.OBLIGATION,
                backend_refs=["expr_ast"],
                backend_metadata={"must": f"income >= {threshold}"},
            )
        ],
    )


def _read_report(cas: FileSystemCAS, report: NormImpactReport) -> NormImpactReport:
    assert report.cas_artifact_id is not None
    return NormImpactReport.model_validate(
        from_canonical_bytes(cas.get_bytes(ArtifactID.model_validate(report.cas_artifact_id)))
    )


def _store_selected_payload(
    cas: FileSystemCAS, payload: dict[str, object], diff_ref: ArtifactRef
) -> ArtifactRef:
    return cas.put_json(
        payload,
        PutOptions(
            kind=NormImpactReport.ARTIFACT_KIND,
            media_type=NormImpactReport.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=NormImpactReport.ARTIFACT_SCHEMA_NAME, version="1.1"),
            inputs=[input_ref_from_artifact_ref(diff_ref, role="norm_diff")],
        ),
        return_selected_profile=True,
    )


@pytest.mark.parametrize("override", [None, "empty", "permissive", "restrictive"])
def test_report_checks_the_compared_packs_despite_context_norm_pack(
    tmp_path: Path, override: str | None
) -> None:
    """The compared packs, rather than a caller context entry, supply legal rules."""
    cas = FileSystemCAS(tmp_path / "cas")
    old_pack, new_pack = _pack("pack.old", 1), _pack("pack.new", 3)
    context: dict[str, object] = {"income": 2}
    if override == "empty":
        context["norm_pack"] = NormPack(pack_id="pack.empty", jurisdiction="ua")
    elif override is not None:
        context["norm_pack"] = _pack("pack.override", 0 if override == "permissive" else 5)
    report = NormImpactAnalyzer(cas, passes=("legal",), legal_backend="expr_ast").analyze(
        old_pack, new_pack, context=context, decision_packet_ref="decision.test"
    )
    persisted = _read_report(cas, report)
    assert persisted.old_pack_id == old_pack.pack_id
    assert persisted.new_pack_id == new_pack.pack_id
    assert persisted.new_blockers == 1
    assert persisted.resolved_blockers == 0
    assert len(persisted.compliance_deltas) == 1
    delta = persisted.compliance_deltas[0]
    assert delta.norm_id == "n.income"
    assert delta.transition is ComplianceTransition.NEW_ISSUE
    assert delta.new_issue is not None and delta.new_issue.code == "n.income"
    assert delta.old_issue is None
    assert persisted.passes_executed == ["legal"]
    assert persisted.decision_packet_ref == "decision.test"
    assert persisted.norm_diff_ref is not None
    diff = NormDiff.model_validate(
        from_canonical_bytes(cas.get_bytes(ArtifactID.model_validate(persisted.norm_diff_ref)))
    )
    assert diff.modified_count == 1 and diff.affected_norm_ids == ["n.income"]
    topic = persisted.affected_kpis[0]
    assert topic.kpi_id == "compliance_cost"
    assert topic.estimated_direction == "unknown"
    assert "Candidate Impact Topics" in render_impact_markdown(persisted)


def test_identical_policy_has_no_compliance_transition(tmp_path: Path) -> None:
    """A failing unchanged obligation produces no invented transition or topic."""
    cas = FileSystemCAS(tmp_path / "cas")
    pack = _pack("pack.same", 3)
    report = NormImpactAnalyzer(cas, passes=("legal",), legal_backend="expr_ast").analyze(
        pack, pack, context={"income": 2}
    )
    persisted = _read_report(cas, report)
    assert persisted.metadata["old_issues_total"] == 1
    assert persisted.metadata["new_issues_total"] == 1
    assert persisted.norms_modified == 0
    assert persisted.compliance_deltas == []
    assert persisted.affected_kpis == []


@pytest.mark.parametrize(
    ("old_segments", "new_segments"),
    [(("a/b",), ("a", "b")), ((1,), ("1",))],
    ids=["slash-boundary", "int-versus-string"],
)
def test_distinct_issue_paths_survive_selected_report_readback(
    tmp_path: Path, old_segments: tuple[str | int, ...], new_segments: tuple[str | int, ...]
) -> None:
    """LegalPass and a fresh CAS reader preserve path type and segment boundaries."""

    class PathBackend:
        def evaluate(
            self, norm_pack: NormPack | None, context: dict[str, object]
        ) -> list[ComplianceIssue]:
            assert norm_pack is not None
            segments = old_segments if norm_pack.pack_id == "pack.old" else new_segments
            backend_label = "fixture"
            issue = ComplianceIssue(
                pass_id=backend_label,
                path=["norm_pack", "n.income", *segments],
                message="Same finding",
                severity=IssueSeverity.BLOCKER,
                code="PATH",
            )
            common = issue.model_copy(update={"path": ["norm_pack", "n.income", "common"]})
            return [issue, common, common]

    cas = FileSystemCAS(tmp_path / "cas")
    report = NormImpactAnalyzer(
        cas, passes=("legal",), legal_backend=PathBackend(), report_schema_version="1.1"
    ).analyze(_pack("pack.old", 1), _pack("pack.new", 3))
    assert report.cas_artifact_ref is not None and report.norm_diff_artifact_ref is not None
    reader = FileSystemCAS(cas.root)
    read = load_norm_impact_report(reader, report.cas_artifact_ref)
    assert read.diff_binding == "exact_selected"
    assert read.report.metadata["old_issues_total"] == read.report.metadata["new_issues_total"] == 3
    assert (read.report.new_blockers, read.report.resolved_blockers) == (1, 1)
    assert len(read.report.compliance_deltas) == 2
    deltas = {delta.transition: delta for delta in read.report.compliance_deltas}
    added = deltas[ComplianceTransition.NEW_ISSUE]
    removed = deltas[ComplianceTransition.RESOLVED_ISSUE]
    assert added.new_issue is not None and removed.old_issue is not None
    assert added.new_issue.path == ["norm_pack", "n.income", *new_segments]
    assert removed.old_issue.path == ["norm_pack", "n.income", *old_segments]
    legal_label = "legal"
    assert added.new_issue.pass_id == removed.old_issue.pass_id == legal_label
    markdown = render_impact_markdown(read.report)
    assert f"Previous finding: blocker at `{json.dumps(removed.old_issue.path)}`" in markdown
    assert f"New finding: blocker at `{json.dumps(added.new_issue.path)}`" in markdown

    # The default writer gains the same transitions with the unbound 1.0 view.
    default = NormImpactAnalyzer(cas, passes=("legal",), legal_backend=PathBackend()).analyze(
        _pack("pack.old", 1), _pack("pack.new", 3)
    )
    assert default.cas_artifact_id is not None
    default_read = load_norm_impact_report(reader, default.cas_artifact_id)
    assert default_read.diff_binding == "legacy_unbound"
    assert default_read.report.schema_version == "1.0"
    assert default_read.report.report_id == read.report.report_id
    assert default_read.report.metadata["issue_path_profile"] == "typed_segments_v1"
    assert default_read.report.compliance_deltas == read.report.compliance_deltas

    payload = read.report.model_dump(mode="json")
    assert payload["metadata"].pop("issue_path_profile") == "typed_segments_v1"
    missing_profile = _store_selected_payload(cas, payload, report.norm_diff_artifact_ref)
    with pytest.raises(ValueError, match="report_compliance_delta_inconsistent"):
        load_norm_impact_report(reader, missing_profile)

    payload["metadata"]["issue_path_profile"] = "unrecognized"
    unknown_profile = _store_selected_payload(cas, payload, report.norm_diff_artifact_ref)
    with pytest.raises(ValueError, match="report_issue_path_profile_unsupported"):
        load_norm_impact_report(reader, unknown_profile)


def test_historical_selected_report_replays_original_issue_path_profile(tmp_path: Path) -> None:
    """The original 1.1 profile paired some distinct paths into a severity change."""
    cas = FileSystemCAS(tmp_path / "cas")
    report = NormImpactAnalyzer(
        cas, passes=("legal",), legal_backend="expr_ast", report_schema_version="1.1"
    ).analyze(_pack("pack.old", 1), _pack("pack.new", 3), context={"income": 2})
    assert report.norm_diff_artifact_ref is not None
    legal_label = "legal"
    old_issue = ComplianceIssue(
        pass_id=legal_label,
        path=["norm_pack", "n.income", "a/b"],
        message="Same finding",
        severity=IssueSeverity.WARNING,
        code="PATH",
    )
    historical_delta = ComplianceDelta(
        norm_id="n.income",
        pass_id=legal_label,
        fingerprint="issue.sha256_6b04e2666dea90af8e33d73380cf716b9d09a6e3cbb1db5bb485546a3c43ef2d",
        transition=ComplianceTransition.SEVERITY_CHANGE,
        old_issue=old_issue,
        new_issue=old_issue.model_copy(
            update={
                "path": ["norm_pack", "n.income", "a", "b"],
                "severity": IssueSeverity.BLOCKER,
            }
        ),
    )

    payload = _read_report(cas, report).model_dump(mode="json")
    payload["metadata"].pop("issue_path_profile")
    payload["metadata"].update(
        old_issues_total=1,
        new_issues_total=1,
        legal_backend="custom",
        legal_evaluation_scope="backend_semantics_not_established",
    )
    payload.update(
        compliance_deltas=[historical_delta.model_dump(mode="json")],
        new_blockers=0,
        severity_changed=1,
    )
    historical = _store_selected_payload(cas, payload, report.norm_diff_artifact_ref)
    reader = FileSystemCAS(cas.root)
    read = load_norm_impact_report(reader, historical)
    assert read.diff_binding == "exact_selected"
    assert read.report.compliance_deltas == [historical_delta]

    payload["metadata"]["issue_path_profile"] = "typed_segments_v1"
    misdeclared = _store_selected_payload(cas, payload, report.norm_diff_artifact_ref)
    with pytest.raises(ValueError, match="report_compliance_delta_inconsistent"):
        load_norm_impact_report(reader, misdeclared)


@pytest.mark.parametrize("passes", [("legal", "legal"), ("legal", "safety", "legal", "safety")])
def test_duplicate_pass_plan_preserves_single_execution_report(
    tmp_path: Path, passes: tuple[str, ...]
) -> None:
    """Duplicate plan entries cannot manufacture additional compliance blockers."""
    cas = FileSystemCAS(tmp_path / "cas")
    canonical = tuple(dict.fromkeys(passes))
    old_pack, new_pack = _pack("pack.old", 1), _pack("pack.new", 3)
    expected = NormImpactAnalyzer(cas, passes=canonical, legal_backend="expr_ast").analyze(
        old_pack, new_pack, context={"income": 2}
    )
    actual = NormImpactAnalyzer(cas, passes=passes, legal_backend="expr_ast").analyze(
        old_pack, new_pack, context={"income": 2}
    )
    persisted = _read_report(FileSystemCAS(tmp_path / "cas"), actual)
    assert persisted.new_blockers == 1
    assert persisted.passes_executed == list(canonical)
    assert persisted.metadata["new_issues_total"] == expected.metadata["new_issues_total"]
    assert persisted.compliance_deltas == expected.compliance_deltas
    assert persisted.report_id == expected.report_id
    assert persisted.norm_diff_ref == expected.norm_diff_ref
    assert actual.cas_artifact_id == expected.cas_artifact_id


def test_cli_duplicate_pass_plan_is_canonical_after_persistence(tmp_path: Path, capsys) -> None:
    """The actual CLI consumer uses the admitted unique pass sequence."""
    paths = [tmp_path / "old.json", tmp_path / "new.json"]
    for path, pack in zip(paths, [_pack("pack.old", 1), _pack("pack.new", 3)], strict=True):
        path.write_text(pack.model_dump_json(), encoding="utf-8")
    code = main(
        [
            "lex",
            "impact",
            *(str(p) for p in paths),
            "--passes",
            "legal,legal,safety,legal,safety",
            "--format",
            "json",
            "--cas-root",
            str(tmp_path / "cas"),
        ]
    )
    assert code == 0
    report = NormImpactReport.model_validate(json.loads(capsys.readouterr().out))
    persisted = _read_report(FileSystemCAS(tmp_path / "cas"), report)
    assert persisted.passes_executed == ["legal", "safety"]
    assert persisted.schema_version == "1.0"


def test_explicit_empty_pass_plan_is_preserved(tmp_path: Path) -> None:
    """An empty API plan performs a norm comparison without silently adding checks."""
    cas = FileSystemCAS(tmp_path / "cas")
    report = NormImpactAnalyzer(cas, passes=(), legal_backend="expr_ast").analyze(
        _pack("pack.old", 1), _pack("pack.new", 3), context={"income": 2}
    )
    persisted = _read_report(cas, report)
    assert persisted.passes_executed == []
    assert persisted.metadata["new_issues_total"] == 0
    assert persisted.norms_modified == 1


def test_pass_plan_is_frozen_at_admission(tmp_path: Path) -> None:
    """An accepted mutable caller container cannot change the validated dispatch plan."""
    cas = FileSystemCAS(tmp_path / "cas")
    requested = ["legal"]
    analyzer = NormImpactAnalyzer(cas, passes=requested)  # type: ignore[arg-type]
    requested.append("legla")
    persisted = _read_report(cas, analyzer.analyze(_pack("pack.old", 1), _pack("pack.new", 3)))
    assert persisted.passes_executed == ["legal"]


@pytest.mark.parametrize("passes", [("unknown",), ("legal", "legla"), ("",)])
def test_unknown_pass_cannot_be_attested_as_executed(
    tmp_path: Path, passes: tuple[str, ...]
) -> None:
    """Unsupported configuration is refused before a plausible report is produced."""
    cas = FileSystemCAS(tmp_path / "cas")
    with pytest.raises(ValueError, match="Unsupported impact pass"):
        NormImpactAnalyzer(cas, passes=passes).analyze(_pack("pack.old", 1), _pack("pack.new", 3))


def test_cli_refuses_unknown_pass_without_publishing_report(tmp_path: Path, capsys) -> None:
    """The real CLI turns an unsupported pass into an error without report output."""
    old_path, new_path = tmp_path / "old.json", tmp_path / "new.json"
    old_path.write_text(_pack("pack.old", 1).model_dump_json(), encoding="utf-8")
    new_path.write_text(_pack("pack.new", 3).model_dump_json(), encoding="utf-8")
    output_path = tmp_path / "report.json"
    code = main(
        [
            "lex",
            "impact",
            str(old_path),
            str(new_path),
            "--passes",
            "legal,legla",
            "--format",
            "json",
            "--output",
            str(output_path),
            "--cas-root",
            str(tmp_path / "cas"),
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "Unsupported impact pass" in captured.err
    assert not output_path.exists()
    assert captured.out == ""


def test_cli_native_valid_plan_keeps_historical_json_schema(tmp_path: Path, capsys) -> None:
    """A supported CLI invocation emits the same versioned report for CAS readback."""
    paths = [tmp_path / "old.json", tmp_path / "new.json"]
    for path, pack in zip(paths, [_pack("pack.old", 1), _pack("pack.new", 3)], strict=True):
        path.write_text(pack.model_dump_json(), encoding="utf-8")
    code = main(
        [
            "lex",
            "impact",
            *(str(p) for p in paths),
            "--passes",
            "legal",
            "--format",
            "json",
            "--cas-root",
            str(tmp_path / "cas"),
        ]
    )
    assert code == 0
    report = NormImpactReport.model_validate(json.loads(capsys.readouterr().out))
    assert report.schema_version == "1.0"
    assert report.passes_executed == ["legal"]
    assert report.norms_modified == 1
    assert (
        _read_report(FileSystemCAS(tmp_path / "cas"), report).norm_diff_ref == report.norm_diff_ref
    )
