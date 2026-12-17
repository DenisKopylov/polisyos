from __future__ import annotations

import hashlib
import json
import pickle
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

from polisyos.data_forge.domains.ukraine.manifests import (
    ArtifactRecord,
    BuildRunManifest,
    NormalizedArtifactManifest,
    PartAGateCollectionContext,
    PartAGateExecutionReceipt,
    PartAGateManifest,
    PytestCasePhaseReport,
    ValidationFinding,
    load_manifest,
    write_manifest,
)
from polisyos.data_forge.domains.ukraine.models import (
    StageConfig,
    StageId,
    build_default_pipeline_config,
)
from polisyos.data_forge.domains.ukraine.orchestrator import (
    UkraineDataOrchestrator,
)
from polisyos.data_forge.domains.ukraine.server import OpsCompositionRequiredError
from tools.ops_runners.ukraine_data.server_bootstrap import (
    build_orchestrator as build_ops_orchestrator,
)


def _synthetic_c7_collection_context() -> PartAGateCollectionContext:
    """Build collection context for unit stubs, not actual C7 execution proof."""

    return PartAGateCollectionContext(
        profile="policyos.ukraine.c7.collection.v1",
        plugin_autoload="disabled",
        pluggy_version="synthetic-unit-fixture",
        ambient_controls="sanitized",
        hook_capture="before_collection_modifyitems",
        pytest_arguments=[
            "-q",
            "-ra",
            "--import-mode=importlib",
            "--strict-markers",
            "-o",
            "addopts=",
            "-p",
            "tools.quality.testing.pytest_workload_receipt",
            "tests/integration/test_c7_synthetic_full_pipeline.py",
        ],
        approved_pytest_addopts=[],
        repo_plugin_source_digests={
            "code:tools/quality/testing/pytest_workload_receipt.py": "sha256:" + "4" * 64
        },
        keyword_expression="",
        mark_expression="",
        collect_only=False,
        deselected_node_ids=[],
        ignored_paths=[],
    )


def _passing_part_a_gate() -> PartAGateManifest:
    """Build a unit-only synthetic gate fixture, not actual C7 execution evidence."""

    node_id = "tests/integration/test_c7_synthetic_full_pipeline.py::test_case"
    receipt = PartAGateExecutionReceipt(
        schema_version="policyos.ukraine.part_a_gate_execution.v2",
        attempt_id="c" * 32,
        test_path="tests/integration/test_c7_synthetic_full_pipeline.py",
        source_sha256="sha256:" + "0" * 64,
        pytest_version="9.0.0",
        config_path="pytest.ini",
        config_sha256="sha256:" + "1" * 64,
        collection_context=_synthetic_c7_collection_context(),
        node_ids=[node_id],
        phase_reports=[
            PytestCasePhaseReport(node_id=node_id, when=phase, outcome="passed", reason=None)
            for phase in ("setup", "call", "teardown")
        ],
        pytest_exit_status=0,
        workload_receipt_sha256="sha256:" + "2" * 64,
        phases_receipt_sha256="sha256:" + "3" * 64,
    )
    return PartAGateManifest(status="passed", passed=True, execution_receipt=receipt)


def test_stage_id_str_enum_preserves_python_and_pydantic_contract() -> None:
    for stage_id in StageId:
        assert str(stage_id) == f"StageId.{stage_id.name}"
        assert format(stage_id) == str(stage_id)
        assert format(stage_id, ">24") == format(f"StageId.{stage_id.name}", ">24")
        assert repr(stage_id) == f"<StageId.{stage_id.name}: {stage_id.value!r}>"
        assert stage_id.value == str(stage_id.value) == stage_id
        assert json.dumps(stage_id) == json.dumps(stage_id.value)
        assert StageConfig(stage_id=stage_id).stage_id is stage_id

    schema = StageConfig.model_json_schema()
    assert schema["$defs"]["StageId"] == {
        "description": "Stable stage identifiers used by the Ukraine data orchestrator.",
        "enum": [
            "bootstrap_server",
            "validate_part_a",
            "d0_p0",
            "d1",
            "d2",
            "d3",
            "d4",
            "d5",
            "demography_source_inventory",
            "full",
            "release",
        ],
        "title": "StageId",
        "type": "string",
    }
    assert schema["properties"]["stage_id"] == {"$ref": "#/$defs/StageId"}
    assert schema["properties"]["required_previous_stages"]["items"] == {"$ref": "#/$defs/StageId"}

    legacy_d3_pickle = bytes.fromhex(
        "80059543000000000000008c2a706f6c6973796f732e646174615f666f7267652e"
        "646f6d61696e732e756b7261696e652e6d6f64656c73948c0753746167654964"
        "9493948c02643394859452942e"
    )
    assert pickle.dumps(StageId.D3) == legacy_d3_pickle


def test_domain_orchestrator_requires_explicit_workspace_root(tmp_path: Path) -> None:
    """Domain composition never infers a repository from its source location."""

    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    implicit = UkraineDataOrchestrator(config)
    explicit_root = tmp_path / "checkout"
    explicit = UkraineDataOrchestrator(config, workspace_root=explicit_root)

    assert implicit.workspace_root is None
    assert explicit.workspace_root == explicit_root


def test_bootstrap_server_writes_expected_outputs(tmp_path: Path) -> None:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    config.server.require_server_for_build = False
    config.server.storage_root = tmp_path / "server-root"
    config.server.workdir = tmp_path / "repo"
    orchestrator = build_ops_orchestrator(config, tmp_path / "checkout")

    summary = orchestrator.bootstrap_server(write_capabilities=True)

    assert summary.status == "completed"
    output_paths = {Path(output.path) for output in summary.manifest.outputs}
    assert config.server.env_path in output_paths
    assert orchestrator.bootstrap_script_path() in output_paths
    assert config.build_root.capability_manifest_path in output_paths


def test_domain_bootstrap_requires_ops_renderer(tmp_path: Path) -> None:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    config.server.require_server_for_build = False
    orchestrator = UkraineDataOrchestrator(config)

    with pytest.raises(OpsCompositionRequiredError, match="Ops-owned"):
        orchestrator.write_bootstrap_script()


def test_build_stage_blocks_when_part_a_gate_is_missing(tmp_path: Path) -> None:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    config.server.require_server_for_build = False
    orchestrator = UkraineDataOrchestrator(config)

    summary = orchestrator.build_stage(StageId.D0_P0)

    assert summary.status == "blocked_by_part_a_gate"
    assert "part_a_gate_manifest.json" in summary.manifest.errors[0]


def test_validate_stage_outputs_reports_missing_artifact(tmp_path: Path) -> None:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    config.server.require_server_for_build = False
    orchestrator = UkraineDataOrchestrator(config)
    orchestrator.ensure_layout()
    write_manifest(
        config.build_root.part_a_gate_manifest_path,
        _passing_part_a_gate(),
    )
    long_component = f"missing_{'x' * 190}"
    missing_path = tmp_path / long_component / "does_not_exist.json"
    assert len(str(missing_path)) > 255
    stage_manifest = BuildRunManifest(
        run_id="d0_test",
        stage_id=StageId.D0_P0,
        status="completed",
        started_at="2026-04-05T00:00:00Z",
        finished_at="2026-04-05T00:00:00Z",
        outputs=[{"path": str(missing_path), "sha256": "", "size_bytes": 0}],
    )
    write_manifest(orchestrator.stage_manifest_path(StageId.D0_P0), stage_manifest)

    summary = orchestrator.validate_stage_outputs(StageId.D0_P0)

    assert summary.status == "failed"
    finding = summary.manifest.findings[0]
    assert finding.code == "missing_output"
    message_limit = ValidationFinding.model_json_schema()["properties"]["message"]["maxLength"]
    assert isinstance(message_limit, int)
    assert len(finding.message) <= message_limit
    assert finding.message.startswith("expected output missing:")
    assert finding.message.endswith("does_not_exist.json")
    # The display message is bounded; the source record retains the complete path.
    assert summary.manifest.inputs[0].path == str(missing_path)
    # Supplied DTO values remain strict; only explicit producer paths project.
    with pytest.raises(ValidationError):
        ValidationFinding(
            severity="error",
            code="missing_output",
            message="x" * (message_limit + 1),
        )


def _seed_explicit_period_d3_inputs(tmp_path: Path) -> UkraineDataOrchestrator:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    config.server.require_server_for_build = False
    orchestrator = UkraineDataOrchestrator(config)
    orchestrator.ensure_layout()
    write_manifest(
        config.build_root.part_a_gate_manifest_path,
        _passing_part_a_gate(),
    )
    write_manifest(
        orchestrator.stage_manifest_path(StageId.D2),
        BuildRunManifest(
            run_id="d2_explicit_period_fixture",
            stage_id=StageId.D2,
            status="completed",
            started_at="2026-04-05T00:00:00Z",
            finished_at="2026-04-05T00:00:00Z",
        ),
    )
    frames = {
        "household_microdata": pd.DataFrame(
            {
                "household_id": ["hh::1", "hh::2"],
                "cell_id": [
                    "cell::01::household_distribution",
                    "cell::02::household_distribution",
                ],
                "period_id": ["2025-12", "2025-12"],
                "income": [1000.0, 800.0],
                "weight": [1.0, 1.0],
                "market_income": [900.0, 700.0],
                "region_code": ["01", "02"],
            }
        ),
        "labor_force_microdata": pd.DataFrame(
            {
                "household_id": ["lfs::1", "lfs::2", "lfs::3", "lfs::4"],
                "cell_id": [
                    "cell::01::labor_market",
                    "cell::01::labor_market",
                    "cell::02::labor_market",
                    "cell::02::labor_market",
                ],
                "period_id": ["2025-12"] * 4,
                "participation_rate": [0.9, 0.8, 0.6, 0.5],
                "weight": [1.0] * 4,
                "employment_flag": [0.8, 0.7, 0.4, 0.5],
                "informal_employment_flag": [0.1] * 4,
                "region_code": ["01", "01", "02", "02"],
            }
        ),
        "pfu_debt": pd.DataFrame(
            {"agent_id": ["agent::1"], "period_id": ["2025-12"], "debt_amount": [10.0]}
        ),
        "wage_arrears": pd.DataFrame(
            {"agent_id": ["agent::1"], "period_id": ["2025-12"], "arrears_amount": [5.0]}
        ),
        "distress_events": pd.DataFrame(
            {
                "agent_id": ["agent::1"],
                "period_id": ["2025-12"],
                "months_to_event": [12],
                "event_flag": [1],
            }
        ),
        "employment_service": pd.DataFrame(
            {
                "agent_id": ["agent::a", "agent::b"],
                "region_code": ["01", "02"],
                "period_id": ["2025-12", "2025-12"],
                "employment_count": [80.0, 45.0],
                "vacancies": [10.0, 6.0],
            }
        ),
        "macro_nbu_derzhstat": pd.DataFrame(
            {
                "metric_id": ["employment_index", "employment_index"],
                "observed_value": [0.82, 0.48],
                "region_code": ["01", "02"],
                "period_id": ["2025-12", "2025-12"],
            }
        ),
    }
    declared_inputs = set(config.stages[StageId.D3.value].required_sources)
    for source_id, frame in frames.items():
        source = config.sources[source_id]
        path = config.build_root.normalized_dir / source_id / source.normalized_artifact
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
        if source_id in declared_inputs:
            write_manifest(
                config.build_root.manifests_dir / source_id / source.manifest_name,
                NormalizedArtifactManifest(
                    source_id=source_id,
                    stage_id=StageId.D3,
                    status="completed",
                    normalized_artifact=ArtifactRecord.from_path(path, row_count=len(frame)),
                    schema_version="1.0",
                ),
            )
    return orchestrator


def test_d3_resume_requires_the_recorded_content_even_at_equal_size(tmp_path: Path) -> None:
    """Reuse intact outputs, then recover a changed file without trusting its length."""
    orchestrator = _seed_explicit_period_d3_inputs(tmp_path)
    previous = orchestrator.build_stage(StageId.D3).manifest
    assert previous.status == "completed"
    assert orchestrator.build_stage(StageId.D3, resume=True).manifest == previous

    (record,) = (
        row for row in previous.outputs if Path(row.path).name == "labor_bias_validation.json"
    )
    path = Path(record.path)
    original = path.read_bytes()
    assert original and ArtifactRecord.from_path(path).sha256 == record.sha256
    path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    changed = ArtifactRecord.from_path(path)
    assert path.stat().st_size == len(original)
    assert changed.sha256 != record.sha256

    rebuilt = orchestrator.build_stage(StageId.D3, resume=True).manifest
    assert rebuilt.status == "completed"
    assert rebuilt.run_id != previous.run_id and rebuilt.resume_from == previous.run_id
    assert path.read_bytes() == original
    assert load_manifest(orchestrator.stage_manifest_path(StageId.D3), BuildRunManifest) == rebuilt
    assert orchestrator.build_stage(StageId.D3, resume=True).manifest == rebuilt


def test_d3_registry_route_preserves_explicit_period_outputs(tmp_path: Path) -> None:
    orchestrator = _seed_explicit_period_d3_inputs(tmp_path)
    config = orchestrator.config
    before = {
        p.relative_to(config.build_root.root)
        for p in config.build_root.root.rglob("*")
        if p.is_file()
    }

    summary = orchestrator.build_stage(StageId.D3)
    persisted = load_manifest(orchestrator.stage_manifest_path(StageId.D3), BuildRunManifest)
    assert isinstance(persisted, BuildRunManifest)
    assert persisted.model_dump(mode="json") == summary.manifest.model_dump(mode="json")

    assert summary.status == persisted.status == "completed"
    assert persisted.stage_id is StageId.D3
    assert persisted.errors == []
    assert persisted.findings == []
    assert persisted.warnings == [
        "logistics_mobility_displacement:Exploratory optional D3 connector.",
        "land_cadastre:Exploratory optional land-use proxy connector.",
        "optional source skipped: logistics_mobility_displacement",
        "optional source skipped: land_cadastre",
    ]
    outputs = {Path(record.path).name: record for record in persisted.outputs}
    assert len(outputs) == len(persisted.outputs)
    assert set(outputs) == set(config.stages[StageId.D3.value].output_artifacts)
    assert len(persisted.inputs) == 5
    assert len({record.path for record in persisted.inputs}) == 5
    assert {Path(record.path).parent.name for record in persisted.inputs} == {
        "household_microdata",
        "labor_force_microdata",
        "pfu_debt",
        "wage_arrears",
        "distress_events",
    }
    assert persisted.metrics == {
        "distress_rows": 1,
        "household_rows": 2,
        "labor_bias_validated": False,
        "labor_rows": 4,
        "labor_validation_overlap_rows": 1,
    }
    # Unaffected logical-content digests were measured from the same fixture at
    # the pre-split execution base. D3 household surfaces are asserted below.
    expected_semantic_sha256 = {
        "corrected_firm_panels.parquet": "ef2964cd876a0660ca411165f33f5c5c14f174a142a5e2f8f58e67b97d3109a9",
        "land_cadastre_skipped_source_manifest.json": "ba7a21b5c5dc8eb86c9131670ffde7708cb008ebb856db185afc12604c0828ff",
        "lesson_registry_seed_v1.json": "abac2bf425cedf8f37409f008985c2d3991e7106bb5e906a45d6fb527611189b",
        "logistics_mobility_displacement_skipped_source_manifest.json": "37b086cd3493c6980db977fd700c8c7a35dad26e35ee1facaf31f32a380bd95c",
        "survival_hazard_estimates.parquet": "8ddb27b4eeba11e0c7dc985933359155a85fa9fb9c84d69059935ca7060df12c",
    }
    assert set(outputs) == set(expected_semantic_sha256) | {
        "calibrated_household_cells.parquet",
        "household_candidate_basis.json",
        "household_candidate_panel.parquet",
        "microsim_survey_contract_v1.json",
        "labor_bias_validation.json",
        "labor_market_corrected_panel.parquet",
        "labor_validation_panel.parquet",
    }
    survey = json.loads(Path(outputs["microsim_survey_contract_v1.json"].path).read_bytes())
    assert survey == {
        "market_income": [900.0, 700.0],
        "weights": [1.0, 1.0],
        "household_ids": ["hh::1", "hh::2"],
        "period_id": ["2025-12", "2025-12"],
        "region_id": ["01", "02"],
        "feature_names": ["income"],
        "features": [[1000.0], [800.0]],
        "sample_design": {
            "weight_source_column": "weight",
            "weight_semantics": "source_values",
            "unit_status": "not_established",
        },
        "metadata": {
            "authority_purpose": "candidate_survey_input",
            "authority_status": "not_established",
            "may_not_use_for": ["governance_admissibility", "legal_authority", "publication"],
            "source_id": "household_microdata",
            "row_count": 2,
            "row_order": "canonical_full_source_row_json",
            "household_id_duplicate_extra_rows": 0,
            "unit_status": "not_established",
            "region_source_column": "region_code",
        },
    }
    for record in persisted.outputs:
        path = Path(record.path)
        assert path.is_file()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == record.sha256
        assert path.stat().st_size == record.size_bytes
        if path.name in expected_semantic_sha256:
            if path.suffix == ".parquet":
                semantic = (
                    pd.read_parquet(path)
                    .to_json(orient="split", date_format="iso", double_precision=12)
                    .encode()
                )
            else:
                semantic = json.dumps(
                    json.loads(path.read_text(encoding="utf-8")),
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            assert hashlib.sha256(semantic).hexdigest() == expected_semantic_sha256[path.name], (
                path.name
            )

    # The second source code remains an unverified local observation.
    # Only the registered first region can contribute to labour comparisons.
    admin = {
        "region_code": "01",
        "period_id": "2025-12",
        "admin_employment_count": 80.0,
        "vacancies": 10.0,
        "admin_employment_rate_proxy": 1.0,
    }
    validation = pd.read_parquet(outputs["labor_validation_panel.parquet"].path)
    pd.testing.assert_frame_equal(
        validation.reset_index(drop=True),
        pd.DataFrame(
            [
                {
                    **admin,
                    "micro_participation_rate": 0.85,
                    "micro_employment_rate": 0.75,
                    "micro_informal_employment_rate": 0.1,
                    "micro_sample_weight": 2.0,
                    "micro_respondent_count": 2,
                    "household_income_mean": 1000.0,
                    "household_weight_sum": 1.0,
                    "macro_labor_signal": 0.82,
                }
            ]
        ),
        check_like=True,
        check_dtype=False,
    )
    corrected = pd.read_parquet(outputs["labor_market_corrected_panel.parquet"].path)
    pd.testing.assert_frame_equal(
        corrected.reset_index(drop=True),
        pd.DataFrame(
            [
                {
                    **admin,
                    "region_correction_factor": 0.75,
                    "corrected_employment_rate": 0.75,
                    "measurement_bias_flag": True,
                    "trust_weight": 0.65,
                }
            ]
        ),
        check_like=True,
        check_dtype=False,
    )
    assert json.loads(Path(outputs["labor_bias_validation.json"].path).read_bytes()) == {
        "schema_version": "1.0",
        "family": "labor_market",
        "bias_validated": False,
        "promotion_allowed": False,
        "overlap_rows": 1,
        "employment_correlation": 0.0,
        "employment_wmape": pytest.approx(1.0 / 3.0),
        "macro_correlation": 0.0,
        "median_correction_factor": 0.75,
        "rationale": ["labor_proxy_remains_proxy_until_bias_validation_improves"],
    }
    # The canonical period repair extended this output after the historical
    # parity capture. Check every original aggregate and every new time field,
    # rather than silently replacing its pre-projection digest with a new one.
    calibrated = pd.read_parquet(outputs["calibrated_household_cells.parquet"].path)
    expected_calibrated = pd.DataFrame(
        {
            "cell_id": ["cell::01::household_distribution", "cell::02::household_distribution"],
            "region_code": ["01", "02"],
            "period_id": ["2025-12", "2025-12"],
            "period_start": ["2025-12-01", "2025-12-01"],
            "period_end": ["2025-12-31", "2025-12-31"],
            "period_disposition": ["valid", "valid"],
            "period_reason": [pd.NA, pd.NA],
            "period_projection_version": ["ukraine_observation_period_v1"] * 2,
            "geography_status": ["regional", "unverified_code"],
            "region_source_values": [["01"], ["02"]],
            "household_income_mean": [1000.0, 800.0],
            "household_income_observed_count": [1, 1],
            "household_income_missing_count": [0, 0],
            "household_income_invalid_weight_count": [0, 0],
            "household_income_value_disposition": ["observed", "observed"],
            "market_income_mean": [900.0, 700.0],
            "market_income_observed_count": [1, 1],
            "market_income_missing_count": [0, 0],
            "market_income_invalid_weight_count": [0, 0],
            "market_income_value_disposition": ["observed", "observed"],
            "total_expenditure_mean": [pd.NA, pd.NA],
            "total_expenditure_observed_count": [0, 0],
            "total_expenditure_missing_count": [1, 1],
            "total_expenditure_invalid_weight_count": [0, 0],
            "total_expenditure_value_disposition": ["missing", "missing"],
            "household_weight_sum": [1.0, 1.0],
            "contributor_count": [1, 1],
            "unit": [pd.NA, pd.NA],
            "dataset_role": [pd.NA, pd.NA],
            "semantic_id": [pd.NA, pd.NA],
            "time_role": [pd.NA, pd.NA],
            "input_source_id": [pd.NA, pd.NA],
            "source_snapshot_id": [pd.NA, pd.NA],
            "source_record_hashes": [[], []],
            "source_hash_missing_count": [1, 1],
            "lineage_status": ["incomplete", "incomplete"],
            "source_status": [pd.NA, pd.NA],
            # No source declaration establishes an absence of bias or a trust score.
            "measurement_bias_flag": [pd.NA, pd.NA],
            "trust_weight": [pd.NA, pd.NA],
        }
    )
    calibrated = calibrated.sort_values("cell_id").reset_index(drop=True)
    for column in ("region_source_values", "source_record_hashes"):
        calibrated[column] = calibrated[column].map(
            lambda values: list(values) if values is not None else None
        )
    pd.testing.assert_frame_equal(calibrated, expected_calibrated, check_dtype=False)

    candidate_panel = pd.read_parquet(outputs["household_candidate_panel.parquet"].path)
    assert list(candidate_panel.columns) == [
        "family",
        "metric_id",
        "region_code",
        "region_source_values",
        "geography_status",
        "quarter_id",
        "source_period_id",
        "period_start",
        "period_end",
        "period_disposition",
        "period_reason",
        "time_grain",
        "time_role",
        "observed_value",
        "value_disposition",
        "observed_value_count",
        "missing_value_count",
        "invalid_weight_count",
        "unit",
        "dataset_role",
        "semantic_id",
        "source_id",
        "source_snapshot_id",
        "source_record_hashes",
        "contributor_count",
        "lineage_status",
        "source_status",
        "population_coverage",
        "custody",
        "currentness",
    ]
    assert len(candidate_panel) == 2
    assert sorted(candidate_panel["region_code"]) == ["01", "02"]
    assert candidate_panel["source_period_id"].tolist() == ["2025-12"] * 2
    assert candidate_panel["lineage_status"].tolist() == ["incomplete"] * 2
    assert candidate_panel["value_disposition"].tolist() == ["withheld_lineage"] * 2
    assert candidate_panel["observed_value"].isna().all()
    assert candidate_panel["contributor_count"].tolist() == [1, 1]
    assert candidate_panel["observed_value_count"].tolist() == [1, 1]
    candidate_basis = json.loads(
        Path(outputs["household_candidate_basis.json"].path).read_text(encoding="utf-8")
    )
    assert candidate_basis["status"] == "incomplete"
    assert candidate_basis["source_row_count"] == 2
    assert candidate_basis["source_record_hashes"] == []
    assert (
        candidate_basis["panel_artifact"]["path"]
        == outputs["household_candidate_panel.parquet"].path
    )
    assert candidate_basis["panel_artifact"]["row_count"] == 2
    assert (
        candidate_basis["panel_artifact"]["sha256"]
        == outputs["household_candidate_panel.parquet"].sha256
    )

    after = {
        p.relative_to(config.build_root.root)
        for p in config.build_root.root.rglob("*")
        if p.is_file()
    }
    created = {path.as_posix() for path in after - before}
    assert created == {
        "calibration/d3/calibrated_household_cells.parquet",
        "calibration/d3/corrected_firm_panels.parquet",
        "calibration/d3/labor_bias_validation.json",
        "calibration/d3/labor_market_corrected_panel.parquet",
        "calibration/d3/labor_validation_panel.parquet",
        "calibration/d3/lesson_registry_seed_v1.json",
        "calibration/d3/microsim_survey_contract_v1.json",
        "calibration/d3/survival_hazard_estimates.parquet",
        "calibration/d3/household_candidate_panel.parquet",
        "calibration/d3/household_candidate_basis.json",
        "manifests/build_run_d3.json",
        "manifests/land_cadastre/skipped_source_manifest.json",
        "manifests/land_cadastre_skipped_source_manifest.json",
        "manifests/logistics_mobility_displacement/skipped_source_manifest.json",
        "manifests/logistics_mobility_displacement_skipped_source_manifest.json",
        "manifests/metrics.prom",
        "manifests/resource_usage.jsonl",
        "manifests/stage_metrics.json",
    }
    labor_report = json.loads(
        Path(outputs["labor_bias_validation.json"].path).read_text(encoding="utf-8")
    )
    assert labor_report["family"] == "labor_market"
    assert labor_report["overlap_rows"] >= 1


def test_d4_registry_route_keeps_governance_handoff_purpose_limited(tmp_path: Path) -> None:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    config.server.require_server_for_build = False
    orchestrator = UkraineDataOrchestrator(config)
    orchestrator.ensure_layout()
    write_manifest(
        config.build_root.part_a_gate_manifest_path,
        _passing_part_a_gate(),
    )
    write_manifest(
        orchestrator.stage_manifest_path(StageId.D3),
        BuildRunManifest(
            run_id="d3_completed_fixture",
            stage_id=StageId.D3,
            status="completed",
            started_at="2026-04-05T00:00:00Z",
            finished_at="2026-04-05T00:00:00Z",
        ),
    )

    summary = orchestrator.build_stage(StageId.D4)

    assert summary.status == "completed"
    assert {Path(record.path).name for record in summary.manifest.outputs} == {
        "d4_governance_request.json"
    }
    request = json.loads(Path(summary.manifest.outputs[0].path).read_text(encoding="utf-8"))
    assert request["authority_purpose"] == "producer_governance_handoff"
    assert "governance_admissibility" in request["may_not_use_for"]
    assert "governance_verdict" not in request
    assert "coverage_threshold" not in request
    assert "waived_signoff_families" not in request


@pytest.mark.parametrize(
    "failure_kind", ["permission", "reader", "reader_restart", "mapper", "mapper_after_first"]
)
def test_d2_failure_receipt_preserves_actual_reader_or_mapper_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
) -> None:
    """The stage's persisted error distinguishes denial, reader and mapper failures."""
    import pyarrow.parquet as parquet

    from polisyos.data_forge.domains.ukraine.builders import sources
    from polisyos.data_forge.domains.ukraine.models import SourceConfig
    from polisyos.ir.observation.contracts import EntityScope, ObservationFamily

    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    source = SourceConfig(
        source_id="reader_failure",
        display_name="reader failure",
        stage_id=StageId.D1,
        normalized_artifact="frame.parquet",
        required_columns=["agent_id", "period_id", "income"],
        metric_columns=["income"],
        observation_family=ObservationFamily.MACRO_STATE,
        entity_scope=EntityScope.AGENT,
    )
    config = config.model_copy(update={"sources": {source.source_id: source}})
    orchestrator = UkraineDataOrchestrator(config)
    orchestrator.ensure_layout()
    path = config.build_root.normalized_dir / source.source_id / source.normalized_artifact
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"agent_id": ["a"], "period_id": ["2024-02"], "income": [1.0]}).to_parquet(path)
    reads: list[Path] = []

    def forbidden_read(path: Path, **_kwargs: object) -> pd.DataFrame:
        reads.append(path)
        raise AssertionError("full reader must not be called")

    monkeypatch.setattr(sources, "_read_parquet_frame", forbidden_read)
    if failure_kind in {"permission", "reader"}:

        def fail_read(_path: Path) -> object:
            if failure_kind == "permission":
                raise PermissionError("controlled source permission denied")
            raise OSError("controlled reader decoder error")

        monkeypatch.setattr(parquet, "ParquetFile", fail_read)
    elif failure_kind == "reader_restart":
        original_reader = parquet.ParquetFile
        calls: list[Path] = []

        class FailAfterFirstBatch:
            def __init__(self, reader: object) -> None:
                self.reader = reader

            def iter_batches(self, **kwargs: object):
                batches = iter(self.reader.iter_batches(**kwargs))
                yield next(batches)
                raise OSError("controlled first reader error")

        def fail_restart(path: Path) -> object:
            calls.append(path)
            if len(calls) == 1:
                return FailAfterFirstBatch(original_reader(path))
            raise OSError("controlled retry reader error")

        monkeypatch.setattr(parquet, "ParquetFile", fail_restart)
    else:
        original_mapper = sources._observation_metric_frames_from_frame

        def fail_mapper(*args: object, **kwargs: object):
            if failure_kind == "mapper_after_first":
                yield next(iter(original_mapper(*args, **kwargs)))
            raise OSError("controlled mapper error")

        monkeypatch.setattr(sources, "_observation_metric_frames_from_frame", fail_mapper)

    summary = orchestrator._run_stage_with_tracking(StageId.D2, inputs=[])
    assert summary.status == "failed"
    receipt = load_manifest(orchestrator.stage_manifest_path(StageId.D2), BuildRunManifest)
    error = " ".join(receipt.errors)
    assert reads == []
    if failure_kind == "permission":
        assert "controlled source permission denied" in error
        assert "observation_full_read_budget_not_established" not in error
    elif failure_kind in {"mapper", "mapper_after_first"}:
        assert "controlled mapper error" in error
        assert "observation_full_read_budget_not_established" not in error
    elif failure_kind == "reader_restart":
        assert "controlled first reader error" in error
        assert "controlled retry reader error" in error
    else:
        assert "controlled reader decoder error" in error
        assert "observation_full_read_budget_not_established" in error
    partial = receipt.metrics["partial_observation_stage"]
    assert partial["status"] == "incomplete"
    has_partial = failure_kind in {"mapper_after_first", "reader_restart"}
    assert partial["confirmed_shard_count"] == (1 if has_partial else 0)
    assert partial["confirmed_monthly_rows"] == (1 if has_partial else 0)
    if has_partial:
        assert len(partial["confirmed_shard_paths"]) == 1
        assert Path(partial["confirmed_shard_paths"][0]).is_file()


def _seed_real_d1_for_resume(
    tmp_path: Path,
) -> tuple[UkraineDataOrchestrator, dict[str, Path], BuildRunManifest]:
    config = build_default_pipeline_config(root=tmp_path / "ukraine")
    config.server.require_server_for_build = False
    orchestrator = UkraineDataOrchestrator(config)
    orchestrator.ensure_layout()
    write_manifest(config.build_root.part_a_gate_manifest_path, _passing_part_a_gate())

    runtime_dir = config.build_root.runtime_dir / StageId.D0_P0.value
    runtime_dir.mkdir(parents=True, exist_ok=True)
    registry_path = runtime_dir / "agent_registry_runtime.parquet"
    pd.DataFrame(
        {
            "agent_id": ["agent::one", "agent::two", "agent::three"],
            "cell_id": ["cell::01", "cell::01", "cell::02"],
            "region_code": ["01", "01", "02"],
            "revenue": [100.0, 120.0, 80.0],
            "assets": [50.0, 55.0, 40.0],
            "liabilities": [10.0, 12.0, 8.0],
            "employees": [5.0, 6.0, 4.0],
        }
    ).to_parquet(registry_path, index=False)
    d0_extra_paths = {
        name: runtime_dir / name
        for name in (
            "cell_registry_region_sector.parquet",
            "geo_index_runtime.parquet",
            "runtime_bundle_manifest.json",
            "slot_family_manifest.json",
            "budget_graph_sparse.npz",
            "procurement_graph_sparse.npz",
        )
    }
    for name, path in d0_extra_paths.items():
        path.write_bytes(("fixture:" + name).encode("utf-8"))
    write_manifest(
        orchestrator.stage_manifest_path(StageId.D0_P0),
        BuildRunManifest(
            run_id="d0_resume_fixture",
            stage_id=StageId.D0_P0,
            status="completed",
            started_at="2026-04-05T00:00:00Z",
            finished_at="2026-04-05T00:00:00Z",
            outputs=[
                ArtifactRecord.from_path(path) for path in (registry_path, *d0_extra_paths.values())
            ],
        ),
    )

    frames = {
        "dps_tax_risk": pd.DataFrame(
            {
                "agent_id": ["agent::one", "agent::two", "agent::three"],
                "period_id": ["2025-01"] * 3,
                "tax_debt": [1.0, 2.0, 3.0],
                "risk_score": [0.1, 0.2, 0.3],
            }
        ),
        "customs_trade": pd.DataFrame(
            {
                "source_agent_id": ["agent::one", "agent::two"],
                "target_agent_id": ["agent::two", "agent::three"],
                "trade_value": [5.0, 7.0],
                "period_id": ["2025-01", "2025-01"],
            }
        ),
        "nszu_payments": pd.DataFrame(
            {
                "source_agent_id": ["agent::one", "agent::two"],
                "target_agent_id": ["agent::two", "agent::three"],
                "payment_amount": [2.0, 3.0],
                "period_id": ["2025-01", "2025-01"],
            }
        ),
    }
    source_paths: dict[str, Path] = {}
    for source_id, frame in frames.items():
        source = config.sources[source_id]
        source_path = config.build_root.normalized_dir / source_id / source.normalized_artifact
        source_path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(source_path, index=False)
        source_paths[source_id] = source_path

    input_paths = [
        registry_path,
        *(source_paths[key] for key in ("dps_tax_risk", "customs_trade", "nszu_payments")),
    ]
    run = orchestrator._run_stage_with_tracking(
        StageId.D1,
        inputs=[ArtifactRecord.from_path(source_path) for source_path in input_paths],
    )
    assert run.status == "completed"
    manifest = load_manifest(orchestrator.stage_manifest_path(StageId.D1), BuildRunManifest)
    return orchestrator, source_paths, manifest


def test_d1_resume_rebuilds_after_current_normalized_input_drift(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    orchestrator, source_paths, previous = _seed_real_d1_for_resume(tmp_path)
    assert orchestrator.build_stage(StageId.D1, resume=True).manifest == previous

    changed_trade = pd.read_parquet(source_paths["customs_trade"])
    changed_trade.loc[0, "trade_value"] += 0.5
    changed_trade.to_parquet(source_paths["customs_trade"], index=False)

    def current_inputs(stage_id: StageId) -> tuple[list[ArtifactRecord], list[str]]:
        assert stage_id is StageId.D1
        paths = [
            *(source_paths[key] for key in ("dps_tax_risk", "customs_trade", "nszu_payments")),
        ]
        return [ArtifactRecord.from_path(path) for path in paths], []

    monkeypatch.setattr(orchestrator, "_materialize_source_inputs", current_inputs)
    resumed = orchestrator.build_stage(StageId.D1, resume=True)

    assert resumed.status == "completed"
    assert resumed.manifest.run_id != previous.run_id
    assert resumed.manifest.resume_from == previous.run_id
    assert {record.path: record.sha256 for record in resumed.manifest.inputs}[
        str(source_paths["customs_trade"])
    ] == ArtifactRecord.from_path(source_paths["customs_trade"]).sha256


@pytest.mark.parametrize(
    ("stage_id", "upstream_change"),
    [
        (StageId.D2, "failed_d1"),
        (StageId.D2, "input_drift"),
        (StageId.D5, "failed_d1"),
        (StageId.D5, "input_drift"),
        (StageId.D5, "d0_cell_drift"),
    ],
)
def test_cached_d2_and_d5_resume_revalidate_upstream_before_return(
    tmp_path: Path,
    stage_id: StageId,
    upstream_change: str,
) -> None:
    orchestrator, source_paths, d1_manifest = _seed_real_d1_for_resume(tmp_path)
    d1_manifest_path = orchestrator.stage_manifest_path(StageId.D1)
    previous_d1_record = ArtifactRecord.from_path(d1_manifest_path)
    if stage_id is StageId.D5:
        write_manifest(
            orchestrator.stage_manifest_path(StageId.D4),
            BuildRunManifest(
                run_id="d4_resume_fixture",
                stage_id=StageId.D4,
                status="completed",
                started_at="2026-04-05T00:00:00Z",
                finished_at="2026-04-05T00:00:00Z",
            ),
        )

    stage_root = (
        orchestrator.config.build_root.calibration_dir
        if stage_id is StageId.D2
        else orchestrator.config.build_root.bundles_dir
    ) / stage_id.value
    cache_outputs: list[ArtifactRecord] = []
    for output_name in orchestrator.config.stages[stage_id.value].output_artifacts:
        if output_name.endswith("/"):
            output_path = stage_root / output_name.rstrip("/")
            output_path.mkdir(parents=True, exist_ok=True)
            (output_path / "cached-content.bin").write_bytes(b"cached")
        else:
            output_path = stage_root / output_name
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"cached")
        cache_outputs.append(ArtifactRecord.from_path(output_path))
    d0_cache_inputs: list[ArtifactRecord] = []
    if stage_id is StageId.D5:
        d0_manifest_path = orchestrator.stage_manifest_path(StageId.D0_P0)
        d0_manifest = load_manifest(d0_manifest_path, BuildRunManifest)
        registry_path = (
            orchestrator.config.build_root.runtime_dir
            / StageId.D0_P0.value
            / "agent_registry_runtime.parquet"
        )
        d0_cache_inputs = [
            ArtifactRecord.from_path(d0_manifest_path),
            *(
                record
                for record in d0_manifest.outputs
                if Path(record.path).resolve() != registry_path.resolve()
            ),
        ]
    cached = BuildRunManifest(
        run_id=f"cached_{stage_id.value}",
        stage_id=stage_id,
        status="completed",
        started_at="2026-04-05T00:00:00Z",
        finished_at="2026-04-05T00:00:00Z",
        inputs=[
            *d1_manifest.inputs,
            *d1_manifest.outputs,
            previous_d1_record,
            *d0_cache_inputs,
        ],
        outputs=cache_outputs,
    )
    write_manifest(orchestrator.stage_manifest_path(stage_id), cached)
    assert orchestrator.build_stage(stage_id, resume=True).manifest == cached

    if upstream_change == "failed_d1":
        write_manifest(
            d1_manifest_path,
            d1_manifest.model_copy(update={"status": "failed"}),
        )
    elif upstream_change == "input_drift":
        changed_trade = pd.read_parquet(source_paths["customs_trade"])
        changed_trade.loc[0, "trade_value"] += 0.5
        changed_trade.to_parquet(source_paths["customs_trade"], index=False)
    else:
        assert upstream_change == "d0_cell_drift" and stage_id is StageId.D5
        cells_path = (
            orchestrator.config.build_root.runtime_dir
            / StageId.D0_P0.value
            / "cell_registry_region_sector.parquet"
        )
        cells_path.write_bytes(b"changed D0 cell registry")

    summary = orchestrator.build_stage(stage_id, resume=True)

    assert summary.status == "blocked_by_previous_stage"
    assert summary.manifest.run_id != cached.run_id
    assert summary.manifest.resume_from == cached.run_id
    assert summary.manifest.outputs == []
    expected_owner = "d0" if upstream_change == "d0_cell_drift" else "d1"
    assert any(expected_owner in error.lower() for error in summary.manifest.errors)
