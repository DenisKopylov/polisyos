from __future__ import annotations

from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.ir.analytics.fairness_audit_report import (
    FairnessAuditReport,
    persist_fairness_audit_report,
)
from polisyos.ir.analytics.sensitivity import (
    EValueResult,
    SensitivityAnalysisBundle,
    SensitivityAnalysisIndex,
    SensitivityResult,
    persist_sensitivity_analysis_bundle,
    persist_sensitivity_result,
)
from polisyos.ir.governance.validation import (
    Phase5GateComponent,
    Phase5ValidationBasis,
    ValidationReport,
    ValidationReportRef,
    load_validation_report,
)
from polisyos.ir.model_layer.canon import CanonViolation
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_EXPLANATION_BUNDLE_REF,
    ARTIFACT_FAIRNESS_AUDIT_REPORT_REF,
    ARTIFACT_SENSITIVITY_ANALYSIS_BUNDLE_REF,
    ARTIFACT_SENSITIVITY_RESULT_REF,
    ARTIFACT_VALIDATION_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.validation import FairnessIntersectionRequirement
from polisyos.scientist.validation.fairness_audit import (
    FairnessAuditConfig,
    FairnessAuditRunner,
    IntersectionalConfig,
    ProtectedAttributeConfig,
    StatisticalTestsConfig,
)
from polisyos.scientist.validation.phase5_preflight import (
    Phase5ArtifactPreflightInput,
    Phase5PublicationResult,
    Phase5ValidationBlocked,
    _shift_component,
    build_phase5_validation_report,
    enforce_phase5_validation_report,
    fairness_intersection_requirements_for_state,
    reissue_phase5_artifact_preflight,
    run_phase5_artifact_preflight,
    selected_phase5_validation_report_for_target,
)


@pytest.mark.parametrize("verdict", ["no_shift_detected", "marginal_shift"])
def test_shift_gate_does_not_promote_self_asserted_power(verdict: str) -> None:
    report = {
        "global_verdict": verdict,
        "power_status": "sufficient",
        "calibration": {"power_summary": {"verified": True}},
        "readiness_impact": {"resulting_readiness": "ready"},
    }
    gate = _shift_component({}, [{"shift_diagnostic_report": report}])
    assert gate.status == "warn"
    assert gate.warnings


def test_shift_gate_preserves_a_confirmed_severe_block() -> None:
    gate = _shift_component(
        {},
        [{"shift_diagnostic_report": {"status": "confirmed", "severity": "severe"}}],
    )
    assert gate.status == "blocked"


def _ctx() -> ExecutionContext:
    return cast("ExecutionContext", object())


def _state(**params: object) -> ExperimentState:
    return ExperimentState(run_id="phase5-test", params=dict(params))


def _persist_fairness_report(
    store: FileSystemCAS,
    report: dict[str, object],
) -> ArtifactRef:
    selected = persist_fairness_audit_report(
        ensure_ir_artifact_store(store),
        FairnessAuditReport.model_validate(report),
    )
    assert selected.manifest_profile_sha256 is not None
    return selected


def _passing_judge_verdict() -> dict[str, object]:
    return {
        "per_judge": {
            name: {"judge_name": name, "passed": True, "is_fatal": True}
            for name in (
                "structural",
                "statistical",
                "robustness",
                "governance",
                "reproducibility",
                "compute",
            )
        },
        "composite_decision": "promote",
        "blocking_failures": [],
        "warnings": [],
    }


def test_validation_report_v3_preserves_legacy_fields_and_phase5_gates() -> None:
    legacy = ValidationReport(error_summary="ok", issues=[])
    assert legacy.schema_version == "3.0"
    assert legacy.verdict == "pass"
    assert legacy.readiness == "ready"

    report = ValidationReport(
        error_summary="blocked",
        issues=[],
        verdict="blocked",
        readiness="blocked",
        phase5_components=[
            Phase5GateComponent(
                name="prior_sensitivity",
                status="blocked",
                blockers=["Prior-sensitivity checks were not run."],
            )
        ],
        gate_failures=["Prior-sensitivity checks were not run."],
    )
    assert report.phase5_components[0].name == "prior_sensitivity"


def test_v2_validation_report_is_readable_for_audit_but_never_enforceable(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    selected = store.put_json(
        {
            "schema_version": "2.0",
            "error_summary": "historical pass",
            "issues": [],
            "verdict": "pass",
            "readiness": "ready",
            "phase5_components": [],
            "gate_failures": [],
            "evidence_refs": [],
        },
        PutOptions(
            kind="scientist.validation_report",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.validation_report", version="2.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    report = load_validation_report(
        ensure_ir_artifact_store(store),
        ValidationReportRef.model_validate(selected.model_dump(mode="json")),
    )

    assert report.schema_version == "2.0"
    assert report.phase5_basis is None
    assert report.verdict == "pass"
    with pytest.raises(Phase5ValidationBlocked):
        enforce_phase5_validation_report(report)

    unselected_ref = ValidationReportRef.model_validate(
        {
            "artifact_id": selected.artifact_id,
            "kind": selected.kind,
            "media_type": selected.media_type,
        }
    )
    with pytest.raises(CanonViolation, match="ir_owned_artifact_selected_profile_not_established"):
        load_validation_report(ensure_ir_artifact_store(store), unselected_ref)


def test_recomputed_phase5_basis_requires_exact_target_and_invocation() -> None:
    with pytest.raises(ValidationError, match="recomputed Phase-5 basis is incomplete"):
        Phase5ValidationBasis(
            assessment="recomputed",
            rule_version="phase5.publication-rules.v1",
            taxonomy_version="phase5.evidence-taxonomy.v1",
            evaluated_at="2026-12-17T00:00:00+00:00",
            source_state_sha256="sha256:" + "0" * 64,
        )


def test_preflight_blocks_prior_sensitivity_not_run() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "contract_id": "foundry.bayesian.posterior_result.v1",
            "prior_sensitivity": {"status": "NOT_RUN"},
        },
        artifact_kind="posterior_result",
    )

    assert report.verdict == "blocked"
    assert "Prior-sensitivity checks were not run." in report.gate_failures
    with pytest.raises(Phase5ValidationBlocked):
        enforce_phase5_validation_report(report)


def test_preflight_blocks_missing_conditional_coverage_for_interval_claim() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "contract_id": "foundry.ml.prediction_interval_result.v1",
            "lower": [0.1],
            "upper": [0.9],
        },
        artifact_kind="prediction_interval_result",
    )

    assert report.verdict == "blocked"
    assert any("conditional coverage" in failure.lower() for failure in report.gate_failures)


def test_preflight_blocks_unbounded_diagnostic_only_explanations() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "kind": "scientist.explanation_bundle",
            "faithfulness_claim": "diagnostic_only",
            "display_policy": "diagnostic_only",
            "berl_validation": {"status": "pass"},
        },
        artifact_kind="scientist.explanation_bundle",
    )

    assert report.verdict == "blocked"
    assert any("bounded-infidelity" in failure for failure in report.gate_failures)
    assert any("diagnostic-only" in failure for failure in report.gate_failures)


def test_preflight_blocks_required_fairness_refusal() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(high_impact=True),
        artifact_payload={"fairness_audit": {"status": "REFUSE"}},
        artifact_kind="scientist.fairness_audit_report",
    )

    assert report.verdict == "blocked"
    assert any(failure == "Fairness audit status is refuse." for failure in report.gate_failures)


def _complete_fairness_audit(
    requirements: tuple[FairnessIntersectionRequirement, ...],
) -> dict[str, object]:
    cells = list(product((0, 1), repeat=3))
    rows = [cell for cell in cells for _ in range(24)]
    protected = {
        name: [row[index] for row in rows]
        for index, name in enumerate(("gender", "age_band", "region"))
    }
    config = FairnessAuditConfig(
        protected_attributes=[
            ProtectedAttributeConfig(name=name) for name in ("gender", "age_band", "region")
        ],
        intersectional=IntersectionalConfig(
            enabled=True,
            max_order=3,
            max_combinations=100,
            max_row_groupings=10_000,
            min_group_n=5,
        ),
        min_group_n=5,
        min_effective_n=5,
        causal_spec_required=False,
        require_pass_to_deploy=False,
        statistical_tests=StatisticalTestsConfig(
            bootstrap_resamples=0,
            random_seed=7,
            multiple_comparison_correction="none",
        ),
    )
    return (
        FairnessAuditRunner(config)
        .run(
            y_true=[label for _ in cells for label in [0, 1] * 12],
            y_pred=[0] * len(rows),
            y_score=[0.3] * len(rows),
            protected=protected,
            intersectional_requirements=requirements,
        )
        .to_validation_report()
    )


def _budget_limited_decisive_fairness_audit(
    requirements: tuple[FairnessIntersectionRequirement, ...],
) -> dict[str, object]:
    cells = list(product((0, 1), repeat=3))
    rows = [cell for cell in cells for _ in range(24)]
    outcomes = [sum(cell) % 2 for cell in rows]
    protected = {
        name: [row[index] for row in rows]
        for index, name in enumerate(("gender", "age_band", "region"))
    }
    config = FairnessAuditConfig(
        protected_attributes=[
            ProtectedAttributeConfig(name=name) for name in ("gender", "age_band", "region")
        ],
        intersectional=IntersectionalConfig(
            enabled=True,
            max_order=3,
            max_combinations=100,
            max_row_groupings=len(rows),
            min_group_n=5,
        ),
        min_group_n=5,
        min_effective_n=5,
        causal_spec_required=False,
        statistical_tests=StatisticalTestsConfig(
            bootstrap_resamples=0,
            random_seed=7,
            multiple_comparison_correction="none",
        ),
    )
    return (
        FairnessAuditRunner(config)
        .run(
            y_true=[label for _ in cells for label in [0, 1] * 12],
            y_pred=outcomes,
            y_score=[0.8 if outcome else 0.2 for outcome in outcomes],
            protected=protected,
            intersectional_requirements=requirements,
        )
        .to_validation_report()
    )


def _multi_group_decisive_fairness_audit(
    requirement: FairnessIntersectionRequirement,
) -> dict[str, object]:
    rows = [
        *(("A", "North") for _ in range(12)),
        *(("A", "South") for _ in range(8)),
        *(("B", "North") for _ in range(8)),
        *(("B", "South") for _ in range(8)),
    ]
    protected = {
        name: [row[index] for row in rows] for index, name in enumerate(("gender", "region"))
    }
    predictions = [int(row != ("B", "South")) for row in rows]
    config = FairnessAuditConfig(
        protected_attributes=[
            ProtectedAttributeConfig(name="gender"),
            ProtectedAttributeConfig(name="region"),
        ],
        intersectional=IntersectionalConfig(
            enabled=True,
            max_order=2,
            max_combinations=20,
            max_row_groupings=10_000,
            min_group_n=1,
        ),
        min_group_n=1,
        min_effective_n=1,
        causal_spec_required=False,
        require_pass_to_deploy=False,
        statistical_tests=StatisticalTestsConfig(
            bootstrap_resamples=0,
            random_seed=13,
            multiple_comparison_correction="none",
        ),
    )
    return (
        FairnessAuditRunner(config)
        .run(
            y_true=[index % 2 for index in range(len(rows))],
            y_pred=predictions,
            y_score=[0.8 if value else 0.2 for value in predictions],
            protected=protected,
            intersectional_requirements=(requirement,),
        )
        .report.model_dump(mode="json")
    )


def _run_required_fairness_gate(
    tmp_path: Path,
    requirement: FairnessIntersectionRequirement,
    report: dict[str, object],
) -> Phase5GateComponent:
    store = FileSystemCAS(tmp_path)
    state = _state(high_impact=True)
    state.artifacts_index[ARTIFACT_FAIRNESS_AUDIT_REPORT_REF] = _persist_fairness_report(
        store, report
    )
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    result = run_phase5_artifact_preflight(
        ctx,
        state,
        Phase5ArtifactPreflightInput(
            artifact_kind="scientist.decision_packet",
            artifact_payload={"fairness_audit": report},
            analyst_facing=False,
            fairness_intersection_requirements=(requirement,),
        ),
    )
    return next(
        component
        for component in result.validation_report.phase5_components
        if component.name == "fairness"
    )


def test_phase5_consumes_case_and_population_intersection_requirements(tmp_path: Path) -> None:
    requirements = (
        FairnessIntersectionRequirement(
            source="problem_statement",
            requirement_id="case-impact",
            source_ref="problem-frame:case-1#distributional-impact",
            attribute_names=["gender", "age_band"],
        ),
        FairnessIntersectionRequirement(
            source="population_requirement",
            requirement_id="population-inclusion",
            source_ref="population:case-1#inclusion",
            attribute_names=["gender", "region"],
        ),
    )
    audit_with_both = _complete_fairness_audit(requirements)
    audit_with_case_only = _complete_fairness_audit(requirements[:1])
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    complete_state = _state(high_impact=True)
    complete_state.artifacts_index[ARTIFACT_FAIRNESS_AUDIT_REPORT_REF] = _persist_fairness_report(
        store, audit_with_both
    )
    missing_state = _state(high_impact=True)
    missing_state.artifacts_index[ARTIFACT_FAIRNESS_AUDIT_REPORT_REF] = _persist_fairness_report(
        store, audit_with_case_only
    )

    complete = run_phase5_artifact_preflight(
        ctx,
        complete_state,
        Phase5ArtifactPreflightInput(
            artifact_kind="scientist.decision_packet",
            artifact_payload={"fairness_audit": audit_with_both},
            analyst_facing=False,
            fairness_intersection_requirements=requirements,
        ),
    )
    missing_scope = run_phase5_artifact_preflight(
        ctx,
        missing_state,
        Phase5ArtifactPreflightInput(
            artifact_kind="scientist.decision_packet",
            artifact_payload={"fairness_audit": audit_with_case_only},
            analyst_facing=False,
            fairness_intersection_requirements=requirements,
        ),
    )

    complete_fairness = next(
        component
        for component in complete.validation_report.phase5_components
        if component.name == "fairness"
    )
    missing_scope_fairness = next(
        component
        for component in missing_scope.validation_report.phase5_components
        if component.name == "fairness"
    )
    assert complete_fairness.status in {"pass", "warn"}
    assert not complete_fairness.blockers
    assert missing_scope_fairness.status == "blocked"
    assert any(
        "did not consume every case and population" in blocker
        for blocker in missing_scope_fairness.blockers
    )
    assert any(
        "could not reconcile every observed group" in blocker
        for blocker in missing_scope_fairness.blockers
    )


def test_phase5_does_not_accept_self_reported_evaluated_intersection(tmp_path: Path) -> None:
    requirement = FairnessIntersectionRequirement(
        source="population_requirement",
        requirement_id="population-inclusion",
        source_ref="population:case-3#inclusion",
        attribute_names=["gender", "region"],
    )
    requirement_payload = requirement.model_dump(mode="json")
    report = FairnessAuditReport(
        status="PASS",
        deployable=True,
        auto_decision_allowed=True,
        audit_id="declared-only-audit",
        input_summary={
            "intersectional_coverage": {
                "complete": True,
                "priority_selection": {
                    "requirements": [requirement_payload],
                    "prioritized_intersections": [
                        {
                            "attribute_names": ["gender", "region"],
                            "sources": [
                                {
                                    "source": "population_requirement",
                                    "requirement_id": "population-inclusion",
                                    "source_ref": "population:case-3#inclusion",
                                }
                            ],
                            "evaluation_status": "evaluated",
                        }
                    ],
                },
            }
        },
    )
    store = FileSystemCAS(tmp_path)
    state = _state(high_impact=True)
    state.artifacts_index[ARTIFACT_FAIRNESS_AUDIT_REPORT_REF] = persist_fairness_audit_report(
        ensure_ir_artifact_store(store), report
    )
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))

    result = run_phase5_artifact_preflight(
        ctx,
        state,
        Phase5ArtifactPreflightInput(
            artifact_kind="scientist.decision_packet",
            artifact_payload={},
            analyst_facing=False,
            fairness_intersection_requirements=(requirement,),
        ),
    )

    fairness = next(
        component
        for component in result.validation_report.phase5_components
        if component.name == "fairness"
    )
    assert fairness.status == "blocked"
    assert any(
        "could not reconcile every observed group" in blocker for blocker in fairness.blockers
    )


def test_explicit_fairness_requirements_resolve_from_workflow_state() -> None:
    case_requirement = FairnessIntersectionRequirement(
        source="problem_statement",
        requirement_id="case-impact",
        source_ref="problem-frame:case-1#distributional-impact",
        attribute_names=["gender", "age_band"],
    )
    population_requirement = FairnessIntersectionRequirement(
        source="population_requirement",
        requirement_id="population-inclusion",
        source_ref="population:case-1#inclusion",
        attribute_names=["gender", "region"],
    )

    resolved = fairness_intersection_requirements_for_state(
        _state(
            fairness_intersection_requirements=[
                case_requirement.model_dump(mode="json"),
                population_requirement.model_dump(mode="json"),
            ]
        )
    )

    assert resolved == (case_requirement, population_requirement)
    assert fairness_intersection_requirements_for_state(_state()) == ()
    with pytest.raises(ValueError, match="source_identity_duplicated"):
        fairness_intersection_requirements_for_state(
            _state(
                fairness_intersection_requirements=[
                    case_requirement.model_dump(mode="json"),
                    case_requirement.model_dump(mode="json"),
                ]
            )
        )


def test_phase5_distinguishes_conclusive_adverse_group_pair(tmp_path: Path) -> None:
    requirement = FairnessIntersectionRequirement(
        source="population_requirement",
        requirement_id="four-cell-population",
        source_ref="population:case-4#four-cell-inclusion",
        attribute_names=["gender", "region"],
    )
    report = _multi_group_decisive_fairness_audit(requirement)
    decisive_tests = [
        test
        for test in report["parity_tests"]
        if test["attribute"] == "gender x region"
        and test["metric"] == "selection_rate"
        and test["status"] == "FAIL"
    ]
    assert len(decisive_tests) == 1
    fairness = _run_required_fairness_gate(tmp_path, requirement, report)

    assert fairness.status == "blocked"
    assert any("conclusive blocking adverse" in blocker for blocker in fairness.blockers)
    assert not any(
        "could not reconcile every observed group" in blocker for blocker in fairness.blockers
    )
    assert fairness.summary is not None
    assert "original protected rows are not available" in fairness.summary


@pytest.mark.parametrize("mutation", ["remove_decisive_pair", "replace_with_duplicate"])
def test_phase5_requires_every_observed_group_reference_pair(
    tmp_path: Path,
    mutation: str,
) -> None:
    requirement = FairnessIntersectionRequirement(
        source="population_requirement",
        requirement_id="four-cell-population",
        source_ref=f"population:case-5#{mutation}",
        attribute_names=["gender", "region"],
    )
    report = _multi_group_decisive_fairness_audit(requirement)
    decisive = next(
        test
        for test in report["parity_tests"]
        if test["attribute"] == "gender x region"
        and test["metric"] == "selection_rate"
        and test["status"] == "FAIL"
    )
    original_tests = list(report["parity_tests"])
    report["parity_tests"] = [
        test for test in original_tests if test["test_id"] != decisive["test_id"]
    ]
    if mutation == "replace_with_duplicate":
        duplicate = next(
            test
            for test in original_tests
            if test["attribute"] == "gender x region"
            and test["metric"] == "selection_rate"
            and test["group"] != decisive["group"]
        )
        report["parity_tests"].append(dict(duplicate))
    report["status"] = "PASS"
    report["deployable"] = True
    report["auto_decision_allowed"] = True

    fairness = _run_required_fairness_gate(tmp_path, requirement, report)

    assert fairness.status == "blocked"
    assert any(
        "could not reconcile every observed group" in blocker for blocker in fairness.blockers
    )
    assert not any("conclusive blocking adverse" in blocker for blocker in fairness.blockers)


def test_phase5_blocks_when_budget_drops_decisive_case_intersection(tmp_path: Path) -> None:
    requirements = (
        FairnessIntersectionRequirement(
            source="problem_statement",
            requirement_id="case-parity-risk",
            source_ref="problem-frame:case-2#parity-risk",
            attribute_names=["gender", "age_band", "region"],
        ),
        FairnessIntersectionRequirement(
            source="population_requirement",
            requirement_id="population-coverage",
            source_ref="population:case-2#coverage",
            attribute_names=["gender", "age_band"],
        ),
    )
    audit = _budget_limited_decisive_fairness_audit(requirements)
    coverage = audit["input_summary"]["intersectional_coverage"]
    case_intersection = next(
        item
        for item in coverage["priority_selection"]["prioritized_intersections"]
        if item["attribute_names"] == ["gender", "age_band", "region"]
    )
    assert all(test["status"] != "FAIL" for test in audit["parity_tests"])
    assert case_intersection["evaluation_status"] == "omitted_resource_budget"
    assert coverage["complete"] is False

    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    state = _state(high_impact=True)
    state.artifacts_index[ARTIFACT_FAIRNESS_AUDIT_REPORT_REF] = _persist_fairness_report(
        store, audit
    )
    result = run_phase5_artifact_preflight(
        ctx,
        state,
        Phase5ArtifactPreflightInput(
            artifact_kind="scientist.decision_packet",
            artifact_payload={"fairness_audit": audit},
            analyst_facing=False,
            fairness_intersection_requirements=requirements,
        ),
    )
    fairness = next(
        component
        for component in result.validation_report.phase5_components
        if component.name == "fairness"
    )
    assert fairness.status == "blocked"
    assert any(
        "could not reconcile every observed group" in blocker for blocker in fairness.blockers
    )


def test_preflight_blocks_sensitivity_indices_without_uncertainty() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "kind": "scientist.sensitivity_analysis_bundle",
            "bundle_id": "bundle-1",
            "indices": [{"name": "sobol_total", "estimate": 0.42}],
        },
        artifact_kind="scientist.sensitivity_analysis_bundle",
    )

    assert report.verdict == "blocked"
    assert any("lacks uncertainty evidence" in failure for failure in report.gate_failures)


def test_preflight_blocks_canonical_sensitivity_bundle_without_indices() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "kind": "scientist.sensitivity_analysis_bundle",
            "bundle_id": "bundle-1",
            "indices": [],
        },
        artifact_kind="scientist.sensitivity_analysis_bundle",
    )

    assert report.verdict == "blocked"
    assert any("no normalized index list" in failure for failure in report.gate_failures)


@pytest.mark.parametrize(
    "source",
    ["historical_bundle", "asserted_scale_index", "legacy_result", "nested_legacy_bundle"],
)
def test_analyst_publication_blocks_selected_unbound_e_value(tmp_path: Path, source: str) -> None:
    writer = FileSystemCAS(tmp_path)
    ir_store = ensure_ir_artifact_store(writer)
    if source == "legacy_result":
        key = ARTIFACT_SENSITIVITY_RESULT_REF
        saved_ref = persist_sensitivity_result(
            ir_store,
            SensitivityResult(
                e_value=1.8,
                e_value_ci_lower=1.3,
                conversion_method="risk_ratio",
                e_value_result=EValueResult(
                    raw_effect=1.25,
                    rr_equivalent=1.25,
                    method="risk_ratio",
                    ci_rr=(1.08, 1.52),
                ),
                rosenbaum_gamma=1.4,
            ),
        )
    else:
        key = ARTIFACT_SENSITIVITY_ANALYSIS_BUNDLE_REF
        source_payloads = {}
        if source == "historical_bundle":
            index = SensitivityAnalysisIndex(name="e_value", estimate=1.8, ci=(1.3, 1.8))
        elif source == "asserted_scale_index":
            index = SensitivityAnalysisIndex(
                name="sensitivity",
                parameter="E-Value",
                estimate=1.8,
                standard_error=0.1,
                metadata={"effect_scale": "risk_ratio", "run_id": "phase5-test"},
            )
        else:
            index = SensitivityAnalysisIndex(
                name="rosenbaum_gamma", estimate=1.4, standard_error=0.1
            )
            source_payloads = {
                "legacy": {"sensitivity_auto": {"e_value": 1.8, "conversion_method": "risk_ratio"}}
            }
        saved_ref = persist_sensitivity_analysis_bundle(
            ir_store,
            SensitivityAnalysisBundle(
                bundle_id=source, indices=[index], source_payloads=source_payloads
            ),
        )
    ref = ArtifactRef.model_validate(saved_ref.model_dump(mode="json"))
    historical_bytes = writer.get_bytes(ref)
    state = ExperimentState(
        run_id="phase5-test",
        params={"judge_verdict": _passing_judge_verdict()},
        artifacts_index={key: ref},
    )
    reader = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=reader))

    result = run_phase5_artifact_preflight(
        ctx, state, Phase5ArtifactPreflightInput(artifact_kind="scientist.decision_packet")
    )

    reopened = FileSystemCAS.open_existing_read_only(tmp_path)
    report = load_validation_report(ensure_ir_artifact_store(reopened), result.validation_ref)
    sensitivity = next(c for c in report.phase5_components if c.name == "sensitivity")
    assert not result.publishable
    assert report.verdict == sensitivity.status == "blocked"
    assert str(ref.artifact_id) in sensitivity.evidence_refs
    judges = next(c for c in report.phase5_components if c.name == "six_judges")
    assert judges.status == "blocked"
    assert report.gate_failures == [*sensitivity.blockers, *judges.blockers]
    assert any("selected_effect_scale_not_established" in item for item in sensitivity.blockers)
    assert reopened.get_bytes(ref) == historical_bytes


@pytest.mark.parametrize("source", ["inline_raw", "inline_typed", "typed_ref", "hash_ref"])
def test_analyst_publication_blocks_e_value_in_sensitivity_target(
    tmp_path: Path, source: str
) -> None:
    store = FileSystemCAS(tmp_path)
    candidate = SensitivityResult(e_value=1.8, e_value_ci_lower=1.3, conversion_method="risk_ratio")
    artifact_payload: object = None
    artifact_ref: ArtifactRef | str | None = None
    artifact_kind: str | None = "ir.sensitivity_result"
    if source == "inline_raw":
        artifact_payload = candidate.model_dump(mode="json")
    elif source == "inline_typed":
        artifact_payload = candidate
    else:
        saved_ref = persist_sensitivity_result(ensure_ir_artifact_store(store), candidate)
        artifact_ref = ArtifactRef.model_validate(saved_ref.model_dump(mode="json"))
        if source == "hash_ref":
            artifact_ref = str(artifact_ref.artifact_id)
            artifact_kind = None
    ctx = cast("ExecutionContext", SimpleNamespace(store=FileSystemCAS(tmp_path)))

    result = run_phase5_artifact_preflight(
        ctx,
        _state(judge_verdict=_passing_judge_verdict()),
        Phase5ArtifactPreflightInput(
            artifact_payload=artifact_payload,
            artifact_ref=artifact_ref,
            artifact_kind=artifact_kind,
        ),
    )

    reopened = FileSystemCAS.open_existing_read_only(tmp_path)
    report = load_validation_report(ensure_ir_artifact_store(reopened), result.validation_ref)
    sensitivity = next(c for c in report.phase5_components if c.name == "sensitivity")
    assert not result.publishable
    assert report.verdict == sensitivity.status == "blocked"
    if source == "hash_ref":
        assert set(sensitivity.blockers).issubset(report.gate_failures)
        assert any(
            "phase5_selected_input_profile_not_established" in item for item in report.gate_failures
        )
        assert result.currentness == "not_established"
    else:
        judges = next(c for c in report.phase5_components if c.name == "six_judges")
        assert judges.status == "blocked"
        assert report.gate_failures == [*sensitivity.blockers, *judges.blockers]
    assert any("selected_effect_scale_not_established" in item for item in sensitivity.blockers)


def test_analyst_publication_preserves_independent_sensitivity_indices(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    bundle = SensitivityAnalysisBundle(
        bundle_id="non-e-indices",
        indices=[
            SensitivityAnalysisIndex(
                name="sobol_total", estimate=0.42, ci=(0.2, 0.6), parameter="dose"
            ),
            SensitivityAnalysisIndex(name="rosenbaum_gamma", estimate=1.4, standard_error=0.1),
        ],
        diagnostics={"e_value_status": "not_established", "e_value": None},
        source_payloads={
            "legacy": {
                "sensitivity_auto": {"e_value": None},
                "metadata": {
                    "thresholds": {"e_value": 2.0},
                    "audit_note": "The prior E-value was 1.8",
                },
            }
        },
    )
    saved_ref = persist_sensitivity_analysis_bundle(ensure_ir_artifact_store(store), bundle)
    ref = ArtifactRef.model_validate(saved_ref.model_dump(mode="json"))
    state = ExperimentState(
        run_id="phase5-test",
        params={"judge_verdict": _passing_judge_verdict()},
        artifacts_index={ARTIFACT_SENSITIVITY_ANALYSIS_BUNDLE_REF: ref},
    )

    result = run_phase5_artifact_preflight(
        ctx,
        state,
        Phase5ArtifactPreflightInput(
            artifact_kind="scientist.decision_packet",
            artifact_payload={
                "sensitivity_indices": [bundle.indices[0].model_dump(mode="json")],
                "audit": {
                    "standalone_candidate": {
                        "kind": "ir.sensitivity_result",
                        "e_value": 1.8,
                        "conversion_method": "risk_ratio",
                    }
                },
            },
        ),
    )

    sensitivity = next(
        c for c in result.validation_report.phase5_components if c.name == "sensitivity"
    )
    assert not result.publishable
    assert result.currentness == "not_established"
    assert sensitivity.status == "pass"
    assert str(ref.artifact_id) in sensitivity.evidence_refs
    assert not sensitivity.blockers


def test_sensitivity_bundle_requires_uncertainty_or_explicit_blocking_reason() -> None:
    with pytest.raises(ValidationError):
        SensitivityAnalysisBundle(
            bundle_id="bundle-1",
            indices=[{"name": "sobol_total", "estimate": 0.42}],
        )

    bundle = SensitivityAnalysisBundle(
        bundle_id="bundle-1",
        indices=[{"name": "sobol_total", "estimate": 0.42, "ci": (0.2, 0.6)}],
    )
    assert bundle.indices[0].ci == (0.2, 0.6)


def test_preflight_blocks_strict_advisor_disagreement_states() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(phase5_require_advisor_consensus=True),
        artifact_payload={
            "cross_method_consensus": {
                "status": "not_comparable",
                "recommendation_allowed": False,
            }
        },
        artifact_kind="scientist.method_advisor_result",
    )

    assert report.verdict == "blocked"
    assert any("not_comparable" in failure for failure in report.gate_failures)


def test_preflight_blocks_missing_required_six_judge_stack() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(phase5_require_judge_verdict=True),
        artifact_payload={"summary": "candidate decision packet"},
        artifact_kind="scientist.decision_packet",
    )

    assert report.verdict == "blocked"
    assert any("six-judge" in failure.lower() for failure in report.gate_failures)


def test_preflight_loads_fairness_ref_from_cas(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    fairness_ref = store.put_json(
        {
            "kind": "scientist.fairness_audit_report",
            "status": "REFUSE",
            "deployable": False,
            "auto_decision_allowed": False,
            "audit_id": "audit-1",
        },
        PutOptions(
            kind="scientist.fairness_audit_report",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.fairness_audit_report", version="1.0"),
        ),
        return_selected_profile=True,
    )
    state = ExperimentState(
        run_id="phase5-test",
        params={"high_impact": True},
        artifacts_index={ARTIFACT_FAIRNESS_AUDIT_REPORT_REF: fairness_ref},
    )

    report = build_phase5_validation_report(
        ctx,
        state,
        artifact_payload={"requires_fairness_audit": True},
        artifact_kind="scientist.decision_packet",
    )

    assert report.verdict == "blocked"
    assert str(fairness_ref.artifact_id) in report.evidence_refs
    assert any(failure == "Fairness audit status is refuse." for failure in report.gate_failures)


@pytest.mark.parametrize(
    ("reference", "expected_error"),
    [
        ("not-an-artifact-ref", "phase5_artifact_ref_invalid"),
        ("sha256:" + "1" * 64, "phase5_selected_input_profile_not_established"),
        (
            {
                "artifact_id": "sha256:" + "0" * 64,
                "kind": "scientist.other_bundle",
                "media_type": "application/json",
            },
            "phase5_selected_artifact_ref_kind_mismatch",
        ),
        (
            {
                "artifact_id": "sha256:" + "0" * 64,
                "kind": "scientist.explanation_bundle",
                "media_type": "application/json",
            },
            "phase5_selected_input_profile_not_established",
        ),
        (
            {
                "artifact_id": "sha256:" + "0" * 64,
                "kind": "scientist.explanation_bundle",
                "media_type": "application/json",
                "manifest_profile_sha256": "sha256:not-a-digest",
            },
            "phase5_artifact_ref_invalid",
        ),
    ],
)
def test_preflight_refuses_present_malformed_explanation_refs(
    tmp_path, reference: object, expected_error: str
) -> None:
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    report = build_phase5_validation_report(
        ctx,
        _state(),
        artifact_payload={ARTIFACT_EXPLANATION_BUNDLE_REF: reference},
        artifact_kind="scientist.decision_packet",
    )

    resolution = next(
        component
        for component in report.phase5_components
        if component.name == "evidence_resolution"
    )
    assert resolution.status == "blocked"
    failed_refs = report.normalized_payload["phase5"]["failed_evidence_refs"]
    assert any(expected_error in str(item) for item in failed_refs)


def test_preflight_blocks_underachieved_prior_sensitivity_tier() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "prior_sensitivity": {
                "status": "PASS",
                "readiness_tier_requested": "ReadinessTier.TIER_2",
                "readiness_tier_achieved": "tier_1",
            }
        },
        artifact_kind="foundry.bayesian.posterior_result.v2",
    )

    assert report.verdict == "blocked"
    assert any("tier was not achieved" in failure for failure in report.gate_failures)


def test_analyst_publication_persists_blocking_judge_verdict_when_missing_input(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    result = run_phase5_artifact_preflight(
        ctx,
        _state(),
        Phase5ArtifactPreflightInput(
            artifact_payload={"summary": "analyst packet"},
            artifact_kind="scientist.decision_packet",
            analyst_facing=True,
        ),
    )

    assert not result.publishable
    assert result.judge_verdict_ref is not None
    assert result.validation_report.judge_verdict_ref == str(result.judge_verdict_ref.artifact_id)
    assert any("judge" in failure.lower() for failure in result.validation_report.gate_failures)


def test_analyst_publication_refuses_attached_full_judge_verdict(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    result = run_phase5_artifact_preflight(
        ctx,
        _state(judge_verdict=_passing_judge_verdict()),
        Phase5ArtifactPreflightInput(
            artifact_payload={"summary": "analyst packet"},
            artifact_kind="scientist.decision_packet",
            analyst_facing=True,
        ),
    )

    assert not result.publishable
    assert result.currentness == "not_established"
    assert result.judge_verdict_ref is not None
    assert result.validation_report.verdict == "blocked"
    assert result.judge_verdict.composite_decision == "reject"
    assert "six_judges" in {
        component.name
        for component in result.validation_report.phase5_components
        if component.status == "blocked"
    }


def _present_berl_payload() -> dict[str, object]:
    """Portable real BERL contract input, independently bounded heldout evidence."""
    return {
        "kind": "scientist.explanation_bundle",
        "schema_version": "1.0.0",
        "bundle_id": "portable-berl",
        "created_at": "2026-10-08T00:00:00Z",
        "faithfulness_claim": "bounded",
        "display_policy": "analyst_display",
        "model": {"model_id": "model", "model_hash": "sha256:fixture", "model_class": "linear"},
        "prediction": {
            "prediction_id": "p",
            "row_id": "r",
            "output_name": "y",
            "output_scale": "kg",
            "raw_score": 1.0,
        },
        "feature_context": {
            "feature_values_ref": "fixture:features",
            "feature_schema_version": "1",
        },
        "assumptions": {
            "perturbation_distribution": {"name": "portable"},
            "feature_dependence_policy": {"primary": "marginal"},
        },
        "methods": [
            {
                "method_id": "portable",
                "library": "fixture",
                "library_version": "1",
                "params": {"draws": 100},
                "infidelity": {
                    "point_estimate": 0.002,
                    "upper_bound": 0.01,
                    "confidence": 0.95,
                    "n_eval_perturbations": 100,
                    "residual_cap": 1.0,
                    "bound_type": "empirical_bernstein_heldout",
                    "evaluation_split": "heldout",
                },
            }
        ],
        "audit": {"code_version": "fixture@1", "random_seeds": [1]},
        "validity": {"support_check": {}},
    }


def test_preflight_runs_present_berl_input_and_ignores_success_marker() -> None:
    payload = _present_berl_payload()
    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    component = next(c for c in report.phase5_components if c.name == "explanation")
    assert component.status == "pass"
    payload["methods"][0]["infidelity"]["upper_bound"] = 0.9
    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    assert any("p95_infidelity_upper_bound_exceeds_tolerance" in x for x in report.gate_failures)


@pytest.mark.parametrize(
    ("mutation", "wire_error"),
    [
        ("unknown_version", "explanation_bundle_manifest_contract_mismatch"),
        ("omitted_version", "explanation_bundle_persisted_field_missing"),
        ("coercible_score", "explanation_bundle_persisted_payload_invalid"),
    ],
)
def test_preflight_refuses_construction_only_persisted_explanation_inputs(
    mutation: str, wire_error: str
) -> None:
    payload = _present_berl_payload()
    if mutation == "unknown_version":
        payload["schema_version"] = "9.9.9"
    elif mutation == "omitted_version":
        del payload["schema_version"]
    else:
        payload["prediction"]["raw_score"] = "1.0"

    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    component = next(c for c in report.phase5_components if c.name == "explanation")

    assert component.status == "blocked"
    assert any(wire_error in blocker for blocker in component.blockers)


@pytest.mark.parametrize(
    ("profile", "expected_violation"),
    [
        ("conditional_observational", "conditional_feature_law_unverified"),
        ("future_profile", "feature_dependence_profile_unsupported"),
    ],
)
def test_preflight_blocks_unadmitted_feature_dependence_profiles(
    profile: str,
    expected_violation: str,
) -> None:
    payload = _present_berl_payload()
    policy = payload["assumptions"]["feature_dependence_policy"]
    policy["primary"] = profile
    method = payload["methods"][0]
    method["assumptions"] = {"feature_dependence_policy": profile}
    payload["audit"]["artifact_refs"] = ["cas://self-attested/conditional-law-verified"]

    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    component = next(c for c in report.phase5_components if c.name == "explanation")

    assert component.status == "blocked"
    assert any(expected_violation in blocker for blocker in component.blockers)


def test_preflight_preserves_typed_reason_for_malformed_profile() -> None:
    payload = _present_berl_payload()
    payload["assumptions"]["feature_dependence_policy"]["primary"] = {
        "profile": "conditional_observational"
    }

    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    component = next(c for c in report.phase5_components if c.name == "explanation")

    assert component.status == "blocked"
    assert any("feature_dependence_profile_malformed" in item for item in component.blockers)


def test_preflight_blocks_method_policy_profile_mismatch() -> None:
    payload = _present_berl_payload()
    payload["methods"][0]["assumptions"] = {"feature_dependence_policy": "marginal_interventional"}

    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    component = next(c for c in report.phase5_components if c.name == "explanation")

    assert component.status == "blocked"
    assert any("method_feature_dependence_profile_mismatch" in item for item in component.blockers)


@pytest.mark.parametrize("mutation", ["marker_only", "malformed", "unavailable"])
def test_preflight_fails_closed_when_actual_berl_validation_is_unavailable(
    mutation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _present_berl_payload()
    if mutation == "marker_only":
        payload = {
            "kind": "scientist.explanation_bundle",
            "faithfulness_claim": "bounded",
            "berl_validation": {"status": "pass"},
        }
    elif mutation == "malformed":
        payload["model"] = {"model_id": "model"}
    else:
        import polisyos.scientist.validation.phase5_preflight as phase5

        monkeypatch.setattr(phase5, "_run_berl_validation", lambda record: None)
    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    expected_reason = {
        "marker_only": "feature_dependence_profile_malformed",
        "malformed": "explanation_bundle_persisted_payload_invalid",
        "unavailable": "validation unavailable or input malformed",
    }[mutation]
    assert any(expected_reason in x for x in report.gate_failures)


def test_phase5_reissue_recomputes_rule_stale_report_from_real_engine_and_cas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    import polisyos.scientist.validation.phase5_preflight as phase5
    from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.protocol import NodeOutcome, NodeSpec
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec

    store = FileSystemCAS(tmp_path / "cas")
    payload = {"summary": "stable persisted target"}
    target_ref = store.put_json(
        payload,
        PutOptions(
            kind="scientist.phase5_target",
            media_type="application/json",
            schema=SchemaInfo(name="test.phase5.target", version="1.0"),
        ),
        return_selected_profile=True,
    )
    registry_ref = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    results: list[Phase5PublicationResult] = []

    class _Phase5Node:
        def __init__(self, component_id: str, *, reissue: bool) -> None:
            self.component_id = component_id
            self.reissue = reissue

        @property
        def spec(self) -> NodeSpec:
            reads = ["run_id", "params", "artifacts_index.phase5_target_ref"]
            if self.reissue:
                reads.append(f"artifacts_index.{ARTIFACT_VALIDATION_REPORT_REF}")
            return NodeSpec(
                metadata=ComponentMetadata(
                    component_id=ComponentId.parse(self.component_id),
                    kind=ComponentKind.SCIENTIST_NODE,
                    abi_targets={"world_abi": "1.x"},
                    display_name="Phase-5 currentness test",
                    description="Exercises the real preflight inside a live Engine attempt.",
                    capabilities=Capability.SCIENTIST_NODE,
                ),
                state_reads=reads,
                state_writes=[f"artifacts_index.{ARTIFACT_VALIDATION_REPORT_REF}"],
            )

        def execute(self, node_ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
            selected_target = state.artifacts_index["phase5_target_ref"]
            preflight_input = Phase5ArtifactPreflightInput(
                artifact_ref=selected_target,
                artifact_payload=state.params["phase5_target_payload"],
                artifact_kind="scientist.phase5_target",
                analyst_facing=False,
            )
            if self.reissue:
                previous = ValidationReportRef.model_validate(
                    state.artifacts_index[ARTIFACT_VALIDATION_REPORT_REF].model_dump(mode="json")
                )
                result = reissue_phase5_artifact_preflight(
                    node_ctx,
                    state,
                    preflight_input,
                    previous_ref=previous,
                )
            else:
                result = run_phase5_artifact_preflight(node_ctx, state, preflight_input)
            results.append(result)
            state.artifacts_index[ARTIFACT_VALIDATION_REPORT_REF] = result.validation_ref
            return NodeOutcome(status="ok", state=state)

    def execute_run(
        run_id: str,
        alias: str,
        *,
        payload_for_run: dict[str, str],
        previous_ref: ValidationReportRef | None = None,
    ) -> tuple[ExecutionContext, Any, Phase5PublicationResult]:
        run = RunContext.start(
            store=store,
            registry_bundle=registry_ref,
            run_dir=tmp_path / "runs" / run_id,
            run_id=run_id,
        )
        ctx = ExecutionContext(
            store=store,
            run=run,
            logger=logging.getLogger(f"test.phase5.currentness.{alias}"),
        )
        node_id = f"test.phase5_currentness_{alias}@1.0.0"
        node = _Phase5Node(node_id, reissue=previous_ref is not None)
        registry = NodeRegistry()
        registry.register(node)
        artifacts_index = {"phase5_target_ref": target_ref}
        if previous_ref is not None:
            artifacts_index[ARTIFACT_VALIDATION_REPORT_REF] = previous_ref
        state = ExperimentState(
            run_id=run_id,
            params={"phase5_target_payload": payload_for_run},
            artifacts_index=artifacts_index,
        )
        workflow = WorkflowSpec(
            workflow_id=f"phase5_{alias}",
            nodes=[NodeInvocation(alias=alias, node_id=ComponentId.parse(node_id))],
            required_binds=["run_id"],
        )
        execution = WorkflowExecutor(ctx, registry).execute(workflow, state)
        return ctx, execution, results[-1]

    run_id = "phase5-currentness-test"
    first_ctx, first_execution, first_result = execute_run(
        run_id, "phase5_first", payload_for_run=payload
    )
    assert first_execution.report.nodes[0].status == "ok"
    assert first_result.currentness == "recomputed"
    assert first_result.publishable
    # Even an authentic result and its original context expire at attempt close.
    with pytest.raises(phase5.Phase5ValidationBlocked):
        phase5.enforce_phase5_publication(first_result)
    with pytest.raises(phase5.Phase5ValidationBlocked):
        phase5.enforce_phase5_publication(
            first_result, ctx=first_ctx, state=first_execution.state, target_ref=target_ref
        )
    assert first_result.validation_report.phase5_basis is not None
    first_basis = first_result.validation_report.phase5_basis
    assert first_basis.target is not None
    assert first_basis.target.artifact.manifest_profile_sha256
    assert first_basis.candidate_target_payload_sha256 == first_basis.target.payload_sha256
    assert first_basis.invocation is not None
    assert first_basis.invocation.run_id == run_id
    assert (
        selected_phase5_validation_report_for_target(first_ctx, first_execution.state, target_ref)
        == first_result.validation_ref
    )

    first_manifest = store.get_manifest(first_result.validation_ref)
    first_roles = {item.role for item in first_manifest.inputs}
    assert {
        "target_artifact",
        "engine_attempt_basis",
        "engine_workflow_spec",
        "engine_input_state",
    }.issubset(first_roles)
    assert all(item.manifest_profile_sha256 is not None for item in first_manifest.inputs)

    monkeypatch.setattr(phase5, "PHASE5_RULE_VERSION", "phase5.publication-rules.v2-test")
    reissue_run_id = "phase5-currentness-reissue"
    reissue_ctx, reissue_execution, reissued = execute_run(
        reissue_run_id,
        "phase5_reissue",
        payload_for_run=payload,
        previous_ref=first_result.validation_ref,
    )
    assert reissue_execution.report.nodes[0].status == "ok"
    assert reissued.currentness == "recomputed"
    assert reissued.publishable
    assert reissued.reissue_comparison == "rules_changed_same_inputs"
    assert reissued.validation_report.phase5_reissue is not None
    assert reissued.validation_report.phase5_reissue.prior_rule_version == (
        "phase5.publication-rules.v1"
    )
    reissued_basis = reissued.validation_report.phase5_basis
    assert reissued_basis is not None
    assert reissued_basis.rule_version == "phase5.publication-rules.v2-test"
    assert reissued_basis.invocation is not None
    assert reissued_basis.invocation.run_id == reissue_run_id
    assert reissued_basis.source_state_sha256 == first_basis.source_state_sha256
    assert (
        selected_phase5_validation_report_for_target(
            reissue_ctx, reissue_execution.state, target_ref
        )
        == reissued.validation_ref
    )
    old_report = load_validation_report(
        ensure_ir_artifact_store(store), first_result.validation_ref
    )
    assert old_report.phase5_basis is not None
    assert old_report.phase5_basis.rule_version == "phase5.publication-rules.v1"
    new_roles = {item.role for item in store.get_manifest(reissued.validation_ref).inputs}
    assert "prior_phase5_report_audit" in new_roles

    revoked_ctx, revoked_execution, revoked = execute_run(
        "phase5-currentness-revoked",
        "phase5_revoked",
        payload_for_run={"summary": "changed candidate bytes"},
        previous_ref=reissued.validation_ref,
    )
    assert revoked_execution.report.nodes[0].status == "ok"
    assert not revoked.publishable
    assert revoked.currentness == "not_established"
    revoked_basis = revoked.validation_report.phase5_basis
    assert revoked_basis is not None
    assert revoked_basis.candidate_target_payload_sha256 is not None
    assert revoked_basis.target is not None
    assert revoked_basis.candidate_target_payload_sha256 != revoked_basis.target.payload_sha256
    assert "phase5_target_payload_ref_mismatch" in revoked_basis.limitation_codes
    assert (
        selected_phase5_validation_report_for_target(
            revoked_ctx, revoked_execution.state, target_ref
        )
        is None
    )


def test_publication_result_uses_same_persisted_owner_loaded_report(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polisyos.scientist.validation.phase5_preflight as phase5_preflight

    store = FileSystemCAS(tmp_path / "cas")
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    original_loader = phase5_preflight.load_validation_report
    loaded: list[tuple[object, object]] = []

    def observe_owner_load(store_arg, ref_arg):
        report_arg = original_loader(store_arg, ref_arg)
        loaded.append((ref_arg, report_arg))
        return report_arg

    monkeypatch.setattr(phase5_preflight, "load_validation_report", observe_owner_load)
    result = run_phase5_artifact_preflight(
        ctx,
        _state(judge_verdict=_passing_judge_verdict()),
        Phase5ArtifactPreflightInput(
            artifact_payload={"summary": "analyst packet"},
            artifact_kind="scientist.decision_packet",
            analyst_facing=True,
        ),
    )

    assert not result.publishable
    assert result.currentness == "not_established"
    assert len(loaded) == 1
    loaded_ref, loaded_report = loaded[0]
    assert loaded_ref == result.validation_ref
    assert result.validation_report is loaded_report
    assert result.readiness == loaded_report.readiness
    assert result.publishable == (
        loaded_report.phase5_basis is not None
        and loaded_report.phase5_basis.assessment == "recomputed"
        and loaded_report.verdict not in {"fail", "blocked"}
        and loaded_report.readiness not in {"restricted", "blocked"}
    )
