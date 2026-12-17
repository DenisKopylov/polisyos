from __future__ import annotations

import csv
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import polisyos.runtime.quality.data_quality as data_quality
from polisyos.runtime.quality.data_quality import (
    build_production_data_quality_report,
    normalize_production_data_quality_report,
)
from polisyos.runtime.quality.scorecard import (
    build_quality_scorecard,
    normalize_quality_evidence,
)


def _sha(char: str) -> str:
    return "sha256:" + char * 64


def _sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _production_root(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    root = tmp_path / "production_data"
    bundle_dir = root / "datasets" / "msme_panel_v1"
    bundle_dir.mkdir(parents=True)
    _write_csv(
        bundle_dir / "panel.csv",
        [
            {
                "entity_id": "ua-msme-1",
                "period": "2026-01-31",
                "geography": "UA",
                "population": "wartime_msme",
                "msme_survival_rate": "0.84",
                "wartime_credit_support": "1",
                "label_quality": "audited",
            },
            {
                "entity_id": "ua-msme-2",
                "period": "2026-02-28",
                "geography": "UA",
                "population": "wartime_msme",
                "msme_survival_rate": "0.88",
                "wartime_credit_support": "0",
                "label_quality": "audited",
            },
            {
                "entity_id": "ua-msme-3",
                "period": "2026-03-31",
                "geography": "UA",
                "population": "wartime_msme",
                "msme_survival_rate": "0.81",
                "wartime_credit_support": "1",
                "label_quality": "audited",
            },
        ],
    )
    (bundle_dir / "data_dictionary.json").write_text(
        json.dumps(
            {
                "columns": {
                    "entity_id": {"description": "Firm identifier", "role": "entity_id"},
                    "period": {"description": "Observation month", "role": "time"},
                    "geography": {"description": "ISO country code", "role": "geography"},
                    "population": {"description": "Target population", "role": "population"},
                    "msme_survival_rate": {
                        "description": "Share of MSMEs still active",
                        "metric_id": "msme_survival_rate",
                        "unit": "rate",
                        "construct": "msme_survival",
                    },
                    "wartime_credit_support": {
                        "description": "Credit support exposure",
                        "metric_id": "wartime_credit_support",
                        "unit": "binary",
                    },
                    "label_quality": {"description": "Audit status", "role": "label_quality"},
                },
                "entity_id_columns": ["entity_id"],
                "time_columns": ["period"],
                "geography_columns": ["geography"],
                "population_columns": ["population"],
                "expected_schema": [
                    "entity_id",
                    "period",
                    "geography",
                    "population",
                    "msme_survival_rate",
                    "wartime_credit_support",
                    "label_quality",
                ],
                "coverage": {
                    "geographies": ["UA"],
                    "period_start": "2026-01-31",
                    "period_end": "2026-03-31",
                    "populations": ["wartime_msme"],
                },
                "updated_at": "2026-05-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    manifest = {
        "schema_version": "1.0",
        "generated_at": "2026-05-01T00:00:00Z",
        "bundles": {
            "datasets": {
                "role": "dataset_catalog_snapshot",
                "version_id": "msme_panel_v1",
                "readiness": "ready",
                "path": "datasets/msme_panel_v1",
                "dataset_path": "datasets/msme_panel_v1/panel.csv",
                "data_dictionary_path": "datasets/msme_panel_v1/data_dictionary.json",
                "required_files": ["panel.csv", "data_dictionary.json"],
                "artifact_checksums": {
                    "panel.csv": _sha256_file(bundle_dir / "panel.csv"),
                    "data_dictionary.json": _sha256_file(bundle_dir / "data_dictionary.json"),
                },
            }
        },
    }
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    evidence_context = {
        "root": str(root),
        "manifest_path": str(root / "manifest.json"),
        "manifest_sha256": _sha("m"),
        "bundles": manifest["bundles"],
    }
    return root, evidence_context


def _materialization_refs(**overrides: str) -> dict[str, str]:
    refs = {
        "data_snapshot_ref": _sha("1"),
        "input_bindings_ref": _sha("2"),
        "registry_bundle_ref": _sha("3"),
        "quality_report_ref": _sha("4"),
        "fabric_retrieval_trace_ref": _sha("5"),
    }
    refs.update(overrides)
    return refs


def test_build_production_data_quality_report_names_refs_counts_and_diagnostics(
    tmp_path: Path,
) -> None:
    root, evidence_context = _production_root(tmp_path)

    report = build_production_data_quality_report(
        production_data_root=root,
        evidence_context=evidence_context,
        materialization_refs=_materialization_refs(),
        data_needs=[
            {
                "metric": "msme_survival_rate",
                "geography": "UA",
                "unit": "rate",
                "population": "wartime_msme",
            }
        ],
        claims=[
            {
                "claim_id": "rec_1",
                "claim_family": "recommendation",
                "major": True,
                "data_refs": ["msme_survival_rate"],
            }
        ],
        now=datetime(2026, 5, 13, tzinfo=UTC),
    )

    assert report["schema_version"] == "policyos.runtime.production_data_quality.v1"
    assert report["status"] == "pass"
    assert report["source_bundle_versions"] == {"datasets": "msme_panel_v1"}
    assert report["manifest_checksum"] == _sha("m")
    assert report["data_snapshot_ref"] == _sha("1")
    assert report["input_bindings_ref"] == _sha("2")
    assert report["registry_bundle_ref"] == _sha("3")
    assert report["row_counts"]["datasets"] == 3
    assert report["entity_counts"]["datasets"] == 3
    assert report["bundles"][0]["artifact_integrity"]["status"] == "verified"
    assert {
        item["path"]: item["size_bytes"]
        for item in report["bundles"][0]["artifact_integrity"]["declared_artifacts"]
    } == {
        "panel.csv": (root / "datasets/msme_panel_v1/panel.csv").stat().st_size,
        "data_dictionary.json": (root / "datasets/msme_panel_v1/data_dictionary.json")
        .stat()
        .st_size,
    }
    assert set(report["diagnostics"]) == {
        "schema_drift",
        "missingness",
        "outliers",
        "duplicate_entity_collisions",
        "unit_drift",
        "temporal_leakage",
        "cohort_leakage",
        "label_quality",
        "construct_validity",
        "coverage",
        "recency_ttl",
        "data_dictionary",
    }
    assert report["claim_diagnostics"] == [
        {
            "claim_id": "rec_1",
            "major": True,
            "status": "pass",
            "diagnostics": [],
            "data_refs": ["msme_survival_rate"],
        }
    ]


def test_unresolved_need_without_bundle_role_keeps_claim_scope_conservative(
    tmp_path: Path,
) -> None:
    root, evidence_context = _production_root(tmp_path)

    report = build_production_data_quality_report(
        production_data_root=root,
        evidence_context=evidence_context,
        materialization_refs=_materialization_refs(),
        data_needs=[
            {
                "metric": "msme_survival_rate",
                "geography": "UA",
                "unit": "rate",
                "population": "wartime_msme",
            },
            {"metric": "unresolved_metric", "geography": "UA"},
        ],
        claims=[
            {"claim_id": "affected", "major": True, "data_refs": ["unresolved_metric"]},
            {"claim_id": "unrelated", "major": True, "data_refs": ["msme_survival_rate"]},
            {"claim_id": "unknown_scope", "major": True},
        ],
        now=datetime(2026, 5, 13, tzinfo=UTC),
    )

    unresolved_issue = next(
        issue
        for issue in report["issues"]
        if issue["code"] == "production_data_need_bundle_unresolved"
    )
    assert "bundle_role" not in unresolved_issue
    assert unresolved_issue["metric_ids"] == ["unresolved_metric"]
    claims = {claim["claim_id"]: claim for claim in report["claim_diagnostics"]}
    assert claims["affected"]["status"] == "fail"
    assert claims["unrelated"]["status"] == "pass"
    assert claims["unknown_scope"]["status"] == "fail"
    assert all(
        any(
            diagnostic["code"] == "production_data_need_bundle_unresolved"
            for diagnostic in claims[claim_id]["diagnostics"]
        )
        for claim_id in ("affected", "unknown_scope")
    )


def test_checksum_mismatch_blocks_only_changed_bundle_bytes(tmp_path: Path) -> None:
    root, evidence_context = _production_root(tmp_path)
    dataset_dir = root / "datasets" / "msme_panel_v1"
    reference_dir = root / "reference"
    reference_dir.mkdir()
    panel_bytes = (dataset_dir / "panel.csv").read_bytes()
    dictionary_bytes = (dataset_dir / "data_dictionary.json").read_bytes()
    (reference_dir / "panel.csv").write_bytes(panel_bytes)
    (reference_dir / "data_dictionary.json").write_bytes(dictionary_bytes)
    evidence_context["bundles"]["reference"] = {
        "role": "independent_reference",
        "version_id": "reference_v1",
        "readiness": "ready",
        "path": "reference",
        "dataset_path": "reference/panel.csv",
        "data_dictionary_path": "reference/data_dictionary.json",
        "required_files": ["panel.csv", "data_dictionary.json"],
        "artifact_checksums": {
            "panel.csv": _sha256_file(reference_dir / "panel.csv"),
            "data_dictionary.json": _sha256_file(reference_dir / "data_dictionary.json"),
        },
    }
    (dataset_dir / "panel.csv").write_bytes(panel_bytes + b"\n")

    report = build_production_data_quality_report(
        production_data_root=root,
        evidence_context=evidence_context,
        materialization_refs=_materialization_refs(),
        data_needs=[{"metric": "msme_survival_rate", "geography": "UA"}],
        now=datetime(2026, 5, 13, tzinfo=UTC),
    )
    bundles = {bundle["role"]: bundle for bundle in report["bundles"]}

    assert report["status"] == "fail"
    assert bundles["datasets"]["artifact_integrity"]["status"] == "failed"
    assert bundles["datasets"]["row_count"] == 0
    assert bundles["datasets"]["row_sources"] == []
    assert bundles["reference"]["artifact_integrity"]["status"] == "verified"
    assert bundles["reference"]["row_count"] == 3
    mismatch = next(
        issue
        for issue in report["issues"]
        if issue["code"] == "production_data_artifact_checksum_mismatch"
    )
    assert mismatch["bundle_role"] == "datasets"
    assert mismatch["non_degradable"] is True
    degraded = normalize_production_data_quality_report(
        {**report, "degrade_reason": "The data team will refresh this bundle later."}
    )
    assert degraded["status"] == "fail"


def test_checksum_failure_only_fails_claim_bound_to_its_bundle_metric(
    tmp_path: Path,
) -> None:
    root, evidence_context = _production_root(tmp_path)
    dataset_dir = root / "datasets" / "msme_panel_v1"
    reference_dir = root / "reference"
    reference_dir.mkdir()

    with (dataset_dir / "panel.csv").open(newline="", encoding="utf-8") as handle:
        rows = [
            {
                ("reference_metric" if key == "msme_survival_rate" else key): value
                for key, value in row.items()
            }
            for row in csv.DictReader(handle)
        ]
    _write_csv(reference_dir / "panel.csv", rows)

    dictionary = json.loads((dataset_dir / "data_dictionary.json").read_text(encoding="utf-8"))
    columns = dictionary["columns"]
    columns["reference_metric"] = columns.pop("msme_survival_rate")
    columns["reference_metric"]["metric_id"] = "reference_metric"
    dictionary["expected_schema"] = [
        "reference_metric" if column == "msme_survival_rate" else column
        for column in dictionary["expected_schema"]
    ]
    (reference_dir / "data_dictionary.json").write_text(json.dumps(dictionary), encoding="utf-8")
    evidence_context["bundles"]["reference"] = {
        "role": "independent_reference",
        "version_id": "reference_v1",
        "readiness": "ready",
        "path": "reference",
        "dataset_path": "reference/panel.csv",
        "data_dictionary_path": "reference/data_dictionary.json",
        "required_files": ["panel.csv", "data_dictionary.json"],
        "artifact_checksums": {
            "panel.csv": _sha256_file(reference_dir / "panel.csv"),
            "data_dictionary.json": _sha256_file(reference_dir / "data_dictionary.json"),
        },
    }
    panel = dataset_dir / "panel.csv"
    pristine = panel.read_bytes()
    panel.write_bytes(pristine + b"\n")

    def inspect() -> dict[str, Any]:
        report = build_production_data_quality_report(
            production_data_root=root,
            evidence_context=evidence_context,
            materialization_refs=_materialization_refs(),
            data_needs=[
                {"metric": "msme_survival_rate", "geography": "UA"},
                {"metric": "reference_metric", "geography": "UA"},
            ],
            claims=[
                {"claim_id": "affected", "major": True, "data_refs": ["msme_survival_rate"]},
                {"claim_id": "sibling", "major": True, "data_refs": ["reference_metric"]},
            ],
            now=datetime(2026, 5, 13, tzinfo=UTC),
        )

        return normalize_quality_evidence(
            {"production_data_quality": report}, canary_kind="production"
        )["production_data_quality"]

    report = inspect()
    claims = {claim["claim_id"]: claim for claim in report["claim_diagnostics"]}
    assert report["status"] == "fail"
    assert claims["affected"]["status"] == "fail"
    assert claims["sibling"]["status"] == "pass"

    # Whole-run publication remains blocked when one recommendation is unsafe.
    # Its independent sibling keeps its own outcome in the consumed report.
    panel.write_bytes(pristine)
    bundle = evidence_context["bundles"]["datasets"]
    bundle["recency_ttl_days"] = 2
    expired = inspect()
    assert expired["status"] == "fail"
    assert any(
        d["code"] == "recency_ttl_expired" for d in expired["claim_diagnostics"][0]["diagnostics"]
    )
    assert expired["claim_diagnostics"][1]["status"] == "pass"
    bundle.pop("recency_ttl_days")
    bundle.pop("artifact_checksums")
    unverified = inspect()
    assert unverified["status"] == "warn"
    assert [row["status"] for row in unverified["claim_diagnostics"]] == ["warn", "pass"]


def test_verified_tabular_replacement_during_read_discards_rows(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    root, evidence_context = _production_root(tmp_path)
    panel = root / "datasets" / "msme_panel_v1" / "panel.csv"
    original_bytes = panel.read_bytes()
    original_loader = data_quality._load_rows

    def replace_after_load(path: Path) -> Any:
        loaded = original_loader(path)
        if path == panel:
            path.write_bytes(original_bytes + b"\n")
        return loaded

    monkeypatch.setattr(data_quality, "_load_rows", replace_after_load)
    report = build_production_data_quality_report(
        production_data_root=root,
        evidence_context=evidence_context,
        materialization_refs=_materialization_refs(),
        data_needs=[{"metric": "msme_survival_rate", "geography": "UA"}],
    )

    bundle = report["bundles"][0]
    assert report["status"] == "fail"
    assert bundle["row_count"] == 0
    assert bundle["row_sources"] == []
    assert bundle["artifact_integrity"]["status"] == "failed"
    assert any(
        issue["code"] == "production_data_artifact_changed_after_verification"
        and issue["non_degradable"] is True
        for issue in report["issues"]
    )


def test_verified_dictionary_replacement_during_parse_discards_dictionary(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    root, evidence_context = _production_root(tmp_path)
    dictionary_path = root / "datasets" / "msme_panel_v1" / "data_dictionary.json"
    original_bytes = dictionary_path.read_bytes()
    original_loader = data_quality._load_json_mapping

    def replace_after_load(path: Path | None) -> dict[str, Any]:
        loaded = original_loader(path)
        if path == dictionary_path:
            dictionary_path.write_bytes(original_bytes + b" ")
        return loaded

    monkeypatch.setattr(data_quality, "_load_json_mapping", replace_after_load)
    report = build_production_data_quality_report(
        production_data_root=root,
        evidence_context=evidence_context,
        materialization_refs=_materialization_refs(),
        data_needs=[{"metric": "msme_survival_rate", "geography": "UA"}],
    )

    bundle = report["bundles"][0]
    assert report["status"] == "fail"
    assert bundle["artifact_integrity"]["status"] == "failed"
    assert any(
        issue["code"] == "production_data_artifact_changed_after_verification"
        and issue["path"] == "data_dictionary.json"
        for issue in report["issues"]
    )
    assert any(issue["code"] == "data_dictionary_missing" for issue in report["issues"])


def test_missing_explicit_root_does_not_fall_back_to_neighboring_bundle(tmp_path: Path) -> None:
    valid_root, evidence_context = _production_root(tmp_path)
    missing_root = tmp_path / "missing_production_data"

    report = build_production_data_quality_report(
        production_data_root=missing_root,
        evidence_context=evidence_context,
        materialization_refs=_materialization_refs(),
    )

    bundle = report["bundles"][0]
    assert report["status"] == "fail"
    assert report["production_data_root"] == str(missing_root)
    assert valid_root.exists()
    assert bundle["row_count"] == 0
    assert bundle["row_sources"] == []
    assert any(issue["code"] == "production_data_quality_missing" for issue in report["issues"])


def test_missing_checksum_declaration_is_reported_as_unverified_not_as_verified(
    tmp_path: Path,
) -> None:
    root, evidence_context = _production_root(tmp_path)
    del evidence_context["bundles"]["datasets"]["artifact_checksums"]

    report = build_production_data_quality_report(
        production_data_root=root,
        evidence_context=evidence_context,
        materialization_refs=_materialization_refs(),
        now=datetime(2026, 5, 13, tzinfo=UTC),
    )

    integrity = report["bundles"][0]["artifact_integrity"]
    assert report["status"] == "warn"
    assert integrity["status"] == "not_declared"
    assert set(integrity["unverified_required_files"]) == {"panel.csv", "data_dictionary.json"}
    assert "digests were not verified" in integrity["limitation"]


def test_data_path_symlink_escape_is_rejected_without_fallback(tmp_path: Path) -> None:
    root, evidence_context = _production_root(tmp_path)
    outside = tmp_path / "outside_bundle"
    outside.mkdir()
    dataset_dir = root / "datasets" / "msme_panel_v1"
    (outside / "panel.csv").write_bytes((dataset_dir / "panel.csv").read_bytes())
    (root / "escape").symlink_to(outside, target_is_directory=True)
    evidence_context["bundles"]["datasets"]["dataset_path"] = "escape/panel.csv"

    report = build_production_data_quality_report(
        production_data_root=root,
        evidence_context=evidence_context,
        materialization_refs=_materialization_refs(),
        now=datetime(2026, 5, 13, tzinfo=UTC),
    )

    bundle = report["bundles"][0]
    assert report["status"] == "fail"
    assert bundle["row_count"] == 0
    assert bundle["row_sources"] == []
    assert any(
        issue["code"] == "production_data_quality_missing"
        and issue.get("path") == "escape/panel.csv"
        for issue in report["issues"]
    )


def test_report_fails_fixture_like_or_missing_production_evidence(tmp_path: Path) -> None:
    root, evidence_context = _production_root(tmp_path)

    report = build_production_data_quality_report(
        production_data_root=root,
        evidence_context=evidence_context,
        materialization_refs=_materialization_refs(data_snapshot_ref="fixture://snapshot"),
        data_needs=[{"metric": "unknown_metric", "geography": "UA"}],
        now=datetime(2026, 5, 13, tzinfo=UTC),
    )

    assert report["status"] == "fail"
    assert "production_data_quality_missing" in {issue["code"] for issue in report["issues"]}
    assert report["diagnostics"]["construct_validity"]["status"] == "fail"


def test_major_data_backed_failure_requires_degrade_reason_for_approval(
    tmp_path: Path,
) -> None:
    root, evidence_context = _production_root(tmp_path)
    bundle_dir = root / "datasets" / "msme_panel_v1"
    _write_csv(
        bundle_dir / "panel.csv",
        [
            {
                "entity_id": "ua-msme-1",
                "period": "2026-01-31",
                "geography": "UA",
                "population": "wartime_msme",
                "msme_survival_rate": "",
                "wartime_credit_support": "1",
                "label_quality": "audited",
            },
            {
                "entity_id": "ua-msme-2",
                "period": "2026-02-28",
                "geography": "UA",
                "population": "wartime_msme",
                "msme_survival_rate": "",
                "wartime_credit_support": "0",
                "label_quality": "audited",
            },
        ],
    )
    evidence_context["bundles"]["datasets"]["artifact_checksums"]["panel.csv"] = _sha256_file(
        bundle_dir / "panel.csv"
    )
    report = build_production_data_quality_report(
        production_data_root=root,
        evidence_context=evidence_context,
        materialization_refs=_materialization_refs(production_data_quality_report_ref=_sha("6")),
        data_needs=[{"metric": "msme_survival_rate", "geography": "UA"}],
        claims=[
            {
                "claim_id": "rec_1",
                "claim_family": "recommendation",
                "major": True,
                "data_refs": ["msme_survival_rate"],
            }
        ],
        now=datetime(2026, 5, 13, tzinfo=UTC),
    )
    degraded = normalize_production_data_quality_report(
        {
            **report,
            "degrade_reason": (
                "Known March reporting lag; recommendation is limited to exploratory "
                "screening pending the next administrative extract."
            ),
        }
    )

    assert report["status"] == "fail"
    assert any(
        issue["code"] == "major_recommendation_data_quality_degrade_reason_missing"
        for issue in report["issues"]
    )
    assert degraded["status"] == "warn"
    assert degraded["degrade_reason"]


def test_scorecard_blocks_failing_production_data_quality_report() -> None:
    job_payload = {
        "job_id": "job-quality",
        "run_id": "R_quality",
        "state": "completed",
        "progress": {
            "details": {
                "data_snapshot_ref": _sha("1"),
                "input_bindings_ref": _sha("2"),
                "registry_bundle_ref": _sha("3"),
                "quality_report_ref": _sha("4"),
                "production_data_quality_report_ref": _sha("5"),
                "normative_applicability_report_ref": _sha("6"),
                "fabric_retrieval_trace_ref": _sha("7"),
                "foundry_method_report_ref": _sha("8"),
                "policy_grounding_matrix_ref": _sha("9"),
                "conflict_check_ref": _sha("a"),
                "llm_model_variants": [
                    {
                        "model_variant_id": "qwen_1",
                        "model": "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
                        "provider": "gateway",
                        "status": "completed",
                        "prompt_tokens": 120,
                        "completion_tokens": 32,
                        "total_tokens": 152,
                        "cost_usd": 0.0001,
                    }
                ],
                "run_performance_summary": {"status": "pass"},
            }
        },
    }
    quality_evidence = normalize_quality_evidence(
        {
            "production_data_quality": {
                "status": "fail",
                "issues": [
                    {
                        "code": "major_recommendation_data_quality_failed",
                        "phase": "production_data_quality",
                        "next_action": "Provide a degrade reason or refresh production data.",
                    }
                ],
            },
            "normative_evidence": {"status": "pass"},
            "fabric_retrieval_trace": {"status": "pass"},
            "foundry_method_report": {"status": "pass"},
            "policy_grounding_matrix": {"status": "pass"},
            "conflict_check": {"status": "pass"},
        },
        canary_kind="production",
    )

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gate = next(
        item
        for item in scorecard["quality_gates"]
        if item["name"] == "production_data_quality_present"
    )
    assert gate["status"] == "fail"
    assert scorecard["approval_state"] == "quality_failed"
    assert (
        "major_recommendation_data_quality_failed" in scorecard["approval_eligibility"]["reasons"]
    )


def test_release_quality_consumes_nested_l6_checksums_and_preserves_independent_data(
    tmp_path: Path,
) -> None:
    root, context = _production_root(tmp_path)
    base = root / "simulation"
    kit = base / "production_bundle/bundles/intervention_bundle_v1"
    kit.mkdir(parents=True)
    files = []
    for name in ("intervention_knob_dictionary", "lex_intervention_map"):
        path = kit / f"{name}.json"
        path.write_bytes(b'{"x":1}')
        files.append(
            {
                "path": path.relative_to(base).as_posix(),
                "size_bytes": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        )
    manifest = base / "FINAL_ARTIFACTS_MANIFEST.json"
    manifest.write_text(json.dumps({"files": files}), encoding="utf-8")
    context["bundles"]["ukraine_simulation"] = {
        "role": "ukraine_agent_simulation_baseline",
        "path": "simulation",
        "version_id": "constant",
        "readiness": "ready",
        "required_files": [manifest.name, files[0]["path"]],
        "artifact_checksums": {manifest.name: _sha256_file(manifest)},
    }

    def check() -> dict[str, Any]:
        report = build_production_data_quality_report(
            production_data_root=root,
            evidence_context=context,
            materialization_refs=_materialization_refs(),
            data_needs=[],
            now=datetime(2026, 5, 13, tzinfo=UTC),
        )
        rows = {row["role"]: row["artifact_integrity"] for row in report["bundles"]}
        assert rows["datasets"]["status"] == "verified"
        return rows["ukraine_simulation"]

    assert check()["status"] == "verified"
    for row in files:
        selected = base / str(row["path"])
        selected.write_bytes(b'{"x":2}')
        assert check()["status"] == "failed"
        selected.write_bytes(b'{"x":1}')
        assert check()["status"] == "verified"
    bundle = context["bundles"]["ukraine_simulation"]
    bundle.pop("role")
    bundle["required_files"] = [files[0]["path"]]
    prefixed = f"simulation/{manifest.name}"
    bundle["artifact_checksums"] = {prefixed: _sha256_file(manifest)}
    assert check()["status"] == "verified"
    manifest.write_text(json.dumps({"files": files[:1]}), encoding="utf-8")
    bundle["artifact_checksums"][prefixed] = _sha256_file(manifest)
    assert check()["status"] == "failed"
