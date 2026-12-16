"""Read a modeled adverse cohort and explicit value choices through the same report."""

from __future__ import annotations

import logging
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store, load_core_json_artifact
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.contracts.fabric import DataSnapshot
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.foundry.analysis.distributional import (
    build_distributional_report,
    build_income_quintile_breakdown,
)
from polisyos.ir.analytics.distributional import (
    CohortDimension,
    ImpactDirection,
    MetricUnit,
    load_distributional_report,
    persist_distributional_report,
)
from polisyos.ir.analytics.normative_arbitration import (
    ArbitrationOption,
    NormativeArbitrationResult,
    NormativeModelCompleteness,
    load_normative_arbitration_result,
)
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import (
    NormativeArbitrationPolicy,
    NormativeFrame,
    NormativeOutcomeChannel,
    ProblemDomain,
    ProblemFrame,
    StakeholderOutcomeBinding,
    StakeholderSpec,
    StakeholderUtilityTerm,
)
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.model_layer.types import EntityType
from polisyos.ir.registry.refs import NormativeArbitrationResultRef
from polisyos.ir.trinity import (
    TrinityBundle,
    load_trinity_bundle_artifact,
    persist_trinity_bundle_artifact,
)
from polisyos.scientist.governance.report import GovernanceReport
from polisyos.scientist.nodes.builtins.governance.run_governance import RunGovernanceNode
from polisyos.scientist.nodes.builtins.governance.run_normative_arbitration import (
    RunNormativeArbitrationNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DISTRIBUTIONAL_REPORT_REF,
    ARTIFACT_NORMATIVE_ARBITRATION_RESULT_REF,
    INPUT_TRINITY_BUNDLE_REF,
    REPORT_GOVERNANCE_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState

_COHORTS = ("Q1", "Q2", "Q3", "Q4", "Q5")
_RUN_ID = "R_modeled_cohort_arbitration"
_WEIGHTED = NormativeArbitrationPolicy.WEIGHTED_WELFARE
_PARETO = NormativeArbitrationPolicy.PARETO_FILTER


def _weights_trinity(
    store: FileSystemCAS,
    registry_ref: ArtifactRef,
    snapshot_ref: ArtifactRef,
    weights: dict[str, Decimal],
) -> ArtifactRef:
    problem_frame = ProblemFrame(
        problem_id="modeled_income_cohorts",
        domain=ProblemDomain.SOCIAL,
        stakeholders=[
            StakeholderSpec(stakeholder_id=cohort.lower(), entity_type=EntityType.AGENT)
            for cohort in _COHORTS
        ],
        normative_frame=NormativeFrame(
            default_policy=_WEIGHTED,
            enabled_policies=[_WEIGHTED, _PARETO],
            stakeholder_bindings=[
                StakeholderOutcomeBinding(
                    binding_id=f"{cohort.lower()}_delta",
                    stakeholder_id=cohort.lower(),
                    channel=NormativeOutcomeChannel.DISTRIBUTIONAL_NET_IMPACT,
                    outcome_key=cohort,
                )
                for cohort in _COHORTS
            ],
            utility_terms=[
                StakeholderUtilityTerm(
                    term_id=f"{cohort.lower()}_welfare",
                    stakeholder_id=cohort.lower(),
                    binding_refs=[f"{cohort.lower()}_delta"],
                    welfare_weight=weights[cohort],
                )
                for cohort in _COHORTS
            ],
        ),
    )
    trinity = TrinityBundle(
        problem_frame=problem_frame,
        policy_spec=PolicySpec(policy_id="modeled_income_proposal"),
        model_spec=ModelSpec(
            model_id="modeled_income_fixture",
            data_snapshot_ref=str(snapshot_ref.artifact_id),
            registry_bundle_ref=str(registry_ref.artifact_id),
        ),
    )
    ref = persist_trinity_bundle_artifact(ensure_ir_artifact_store(store), trinity)
    return ArtifactRef.model_validate(ref.model_dump(mode="python"))


def _arbitrate(
    context: ExecutionContext,
    *,
    trinity_ref: ArtifactRef,
    report_ref: ArtifactRef,
    reader: FileSystemCAS,
) -> tuple[NormativeArbitrationResult, ArtifactRef]:
    state = ExperimentState(
        run_id=_RUN_ID,
        inputs={INPUT_TRINITY_BUNDLE_REF: trinity_ref},
        artifacts_index={ARTIFACT_DISTRIBUTIONAL_REPORT_REF: report_ref},
    )
    outcome = RunNormativeArbitrationNode().execute(context, state)
    assert outcome.status == "ok", outcome.error
    result_ref = outcome.state.artifacts_index[ARTIFACT_NORMATIVE_ARBITRATION_RESULT_REF]
    result = load_normative_arbitration_result(
        ensure_ir_artifact_store(reader),
        NormativeArbitrationResultRef.model_validate(result_ref.model_dump(mode="python")),
    )
    return result, result_ref


@pytest.mark.integration
def test_selected_modeled_cohort_keeps_harm_separate_from_weighted_choice(tmp_path: Path) -> None:
    """Changing the declared weights changes the choice and keeps the same cohort fact."""
    writer = FileSystemCAS(tmp_path / "cas")
    reader = FileSystemCAS(writer.root)
    registry_ref = build_default_registry_bundle(writer, return_selected_profile=True).bundle_ref
    modeled_data_ref = writer.put_json(
        {
            "baseline": [10, 10, 20, 20, 40, 40, 60, 60, 80, 80],
            "proposal": [8, 8, 20, 20, 48, 48, 72, 72, 96, 96],
        },
        PutOptions(kind="fixture.modeled_incomes", media_type="application/json"),
        return_selected_profile=True,
    )
    snapshot_ref = writer.put_json(
        DataSnapshot(data_ref=modeled_data_ref),
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[input_ref_from_artifact_ref(modeled_data_ref, role="data")],
        ),
        return_selected_profile=True,
    )
    modeled = load_core_json_artifact(reader, modeled_data_ref)
    before, after = modeled["baseline"], modeled["proposal"]
    aggregate_gain = Fraction(sum(after) - sum(before), len(before))
    assert aggregate_gain == Fraction(34, 5)
    breakdown = build_income_quintile_breakdown(np.asarray(before), np.asarray(after))
    report_ref = persist_distributional_report(
        ensure_ir_artifact_store(writer),
        build_distributional_report([breakdown]),
        inputs=[input_ref_from_artifact_ref(modeled_data_ref, role="modeled_incomes")],
    )
    assert report_ref.manifest_profile_sha256 is not None
    selected_report = ArtifactRef.model_validate(report_ref.model_dump(mode="python"))
    report = load_distributional_report(ensure_ir_artifact_store(reader), report_ref)
    quintiles = report.get_breakdown(CohortDimension.INCOME_QUINTILE)
    assert quintiles is not None and quintiles.primary_metric_unit is MetricUnit.PERCENT
    mean_gain_from_report = sum(
        (item.metric_values["mean_income_after"] - item.metric_values["mean_income_before"])
        * item.population_share
        for item in quintiles.cohorts
    )
    assert mean_gain_from_report == pytest.approx(float(aggregate_gain))
    (low_income,) = report.winners_losers.vulnerable_losers
    assert low_income.cohort_id == "Q1"
    assert low_income.impact_direction is ImpactDirection.NEGATIVE
    actual_losses = {
        item.cohort_id: item.metric_deltas[quintiles.primary_metric] for item in quintiles.cohorts
    }
    expected_deltas = {
        cohort: Fraction(100 * (after[index] - before[index]), before[index])
        for cohort, index in zip(_COHORTS, range(0, len(before), 2), strict=True)
    }
    assert actual_losses == pytest.approx(
        {key: float(value) for key, value in expected_deltas.items()}
    )
    assert report.winners_losers.neutral[0].cohort_id == "Q2"
    assert report.winners_losers.neutral[0].net_impact == 0

    equal = dict.fromkeys(_COHORTS, Decimal("0.2"))
    protect_low_income = dict.fromkeys(_COHORTS, Decimal("0.05"))
    protect_low_income["Q1"] = Decimal("0.8")
    run = RunContext.start(writer, registry_ref, run_id=_RUN_ID, run_dir=tmp_path / "run")
    context = ExecutionContext(store=writer, run=run, logger=logging.getLogger(__name__))
    try:
        equal_ref = _weights_trinity(writer, registry_ref, snapshot_ref, equal)
        unknown_view = selected_report.model_copy(
            update={"manifest_profile_sha256": "sha256:" + "f" * 64}
        )
        missing, missing_ref = _arbitrate(
            context, trinity_ref=equal_ref, report_ref=unknown_view, reader=reader
        )
        assert missing.selected_option is ArbitrationOption.INDETERMINATE
        assert missing.model_completeness is NormativeModelCompleteness.PARTIAL
        assert "missing_binding_value:q2_delta" in missing.warnings
        assert "q2_delta" not in missing.option_matrix[1].binding_values
        assert missing.provenance.distributional_report_ref is None
        assert not any(
            edge.role == "distributional_report" for edge in reader.get_manifest(missing_ref).inputs
        )

        for trinity_ref, weights, choice in (
            (equal_ref, equal, ArbitrationOption.PROPOSAL),
            (
                _weights_trinity(writer, registry_ref, snapshot_ref, protect_low_income),
                protect_low_income,
                ArbitrationOption.BASELINE,
            ),
        ):
            result, result_ref = _arbitrate(
                context, trinity_ref=trinity_ref, report_ref=selected_report, reader=reader
            )
            assert result.model_completeness is NormativeModelCompleteness.COMPLETE
            assert result.selected_option is choice
            if choice is ArbitrationOption.PROPOSAL:
                # The report establishes the calculation and the losing cohort.
                # It does not establish that the observations apply to this decision.
                assert result.provenance.metrics_ref is None
                governed = RunGovernanceNode(default_verdict="approve").execute(
                    context,
                    ExperimentState(
                        run_id=_RUN_ID,
                        inputs={INPUT_TRINITY_BUNDLE_REF: trinity_ref},
                        artifacts_index={
                            ARTIFACT_DISTRIBUTIONAL_REPORT_REF: selected_report,
                            ARTIFACT_NORMATIVE_ARBITRATION_RESULT_REF: result_ref,
                        },
                        params={
                            "governance_profile": {
                                "level": "mvp",
                                "pass_ids": ["normative_arbitration"],
                            }
                        },
                    ),
                )
                assert governed.status == "ok", governed.error
                governance_ref = governed.state.reports_index[REPORT_GOVERNANCE_REPORT_REF]
                governance = GovernanceReport.model_validate_json(
                    reader.get_bytes(governance_ref.artifact_id)
                )
                assert governance.verdict == "needs_revision"
                assert any(
                    issue["code"] == "NORMATIVE_OUTCOME_BASIS_NOT_ESTABLISHED"
                    for issue in governance.issues
                )
            assert result.provenance.distributional_report_ref == str(selected_report.artifact_id)
            assert result.losers == result.tradeoff_certificate.losers == ["q1"]
            assert result.option_matrix[1].binding_values["q2_delta"] == 0
            outcomes = {outcome.policy: outcome for outcome in result.policy_outcomes}
            expected_welfare = sum(
                Fraction(weights[key]) * expected_deltas[key] for key in _COHORTS
            )
            assert outcomes[_WEIGHTED].metrics["weighted_delta"] == float(expected_welfare)
            assert outcomes[_PARETO].selected_option is ArbitrationOption.BASELINE
            assert outcomes[_PARETO].metrics["losers_count"] == 1
            utilities = {row.stakeholder_id: row for row in result.per_stakeholder_utility}
            assert utilities["q1"].delta_utility == -20
            assert utilities["q1"].welfare_weight == float(weights["Q1"])
            persisted_frame = load_trinity_bundle_artifact(
                ensure_ir_artifact_store(reader), trinity_ref
            ).problem_frame.normative_frame
            assert persisted_frame is not None
            assert {
                term.stakeholder_id: term.welfare_weight for term in persisted_frame.utility_terms
            } == {key.lower(): value for key, value in weights.items()}
            inputs = {edge.role: edge for edge in reader.get_manifest(result_ref).inputs}
            assert inputs["distributional_report"] == input_ref_from_artifact_ref(
                selected_report, role="distributional_report"
            )
            assert inputs["trinity_bundle"] == input_ref_from_artifact_ref(
                trinity_ref, role="trinity_bundle"
            )
    finally:
        run.suspend_for_resume()
