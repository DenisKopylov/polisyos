from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from pydantic import ValidationError

from polisyos.runtime.quality.scorecard import build_quality_scorecard
from polisyos.scientist.orchestration.llm.provider_quality import (
    CONTROLLED_GROUNDING_TASK_ID,
    DEFAULT_CONTROLLED_GROUNDING_SCENARIO_PACK_ID,
    DefaultProductionModelChoice,
    ProviderModelQualityObservation,
    ProviderModelQualityThresholds,
    ProviderProfileSelectionGateEvidence,
    ProviderProfileSelectionRule,
    ProviderQualityProbeCase,
    ProviderQualityProbePack,
    ProviderQualityProbeTrial,
    ProviderQualityRubric,
    build_blinded_provider_quality_report,
    build_controlled_grounding_observation,
    build_controlled_provider_model_comparison,
    build_provider_model_quality_ledger,
    compare_provider_models,
    controlled_grounding_task,
    evaluate_provider_quality_probe,
    plan_blinded_provider_quality_trials,
    provider_model_evidence_key,
    select_provider_profile_candidate,
)

NOW = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)


def _observation(
    *,
    provider: str = "simulated",
    model_id: str = "policyos-sim-v1",
    model_fingerprint: str = "fixture-fp",
    lane_kind: str = "simulated",
    scenario_pack_id: str = "public_golden_pack",
    schema_valid: bool = True,
    healing_count: int = 0,
    json_valid: bool = True,
    tool_call_valid: bool = True,
    grounding_valid: bool = True,
    citation_faithfulness_valid: bool = True,
    disagreement_detected: bool = False,
    latency_ms: float = 100.0,
    cost_usd: float = 0.0,
    context_pressure: float = 0.25,
    provider_error_code: str | None = None,
    selected_variant_quality: float = 0.95,
    observed_at: datetime = NOW,
    system_confounded: bool = False,
    confounding_signal: str | None = None,
    upstream_spine_blocker_refs: list[str] | None = None,
) -> ProviderModelQualityObservation:
    return ProviderModelQualityObservation(
        observation_id=f"{provider}-{model_fingerprint}-{latency_ms}",
        lane_id=f"lane-{provider}-{model_fingerprint}-{latency_ms}",
        lane_kind=lane_kind,
        provider=provider,
        model_id=model_id,
        model_fingerprint=model_fingerprint,
        scenario_pack_id=scenario_pack_id,
        scenario_id="scenario-public-1",
        observed_at=observed_at,
        schema_valid=schema_valid,
        healing_count=healing_count,
        json_valid=json_valid,
        tool_call_valid=tool_call_valid,
        grounding_valid=grounding_valid,
        citation_faithfulness_valid=citation_faithfulness_valid,
        disagreement_detected=disagreement_detected,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        context_pressure=context_pressure,
        provider_error_code=provider_error_code,
        selected_variant_quality=selected_variant_quality,
        quarantined=lane_kind == "quarantined_live",
        system_confounded=system_confounded,
        confounding_signal=confounding_signal,
        upstream_spine_blocker_refs=upstream_spine_blocker_refs or [],
        raw_evidence={
            "api_key": "sk-never-leak",
            "hidden_answer": "HIDDEN_HOLDOUT_ANSWER",
            "operator_note": "safe summary",
        },
    )


def test_simulated_lanes_populate_provider_model_quality_metrics() -> None:
    ledger = build_provider_model_quality_ledger(
        [
            _observation(),
            _observation(
                schema_valid=False,
                healing_count=2,
                json_valid=False,
                grounding_valid=False,
                citation_faithfulness_valid=False,
                disagreement_detected=True,
                latency_ms=200.0,
                context_pressure=0.85,
                provider_error_code="schema_validation_failed",
                selected_variant_quality=0.41,
            ),
        ],
        generated_at=NOW,
    )

    key = provider_model_evidence_key(
        provider="simulated",
        model_id="policyos-sim-v1",
        model_fingerprint="fixture-fp",
    )
    entry = ledger.entries_by_key[key]
    metrics = entry.metrics

    assert ledger.schema_version == "policyos.provider_model_quality_ledger.v1"
    assert entry.provider == "simulated"
    assert entry.model_id == "policyos-sim-v1"
    assert entry.model_fingerprint == "fixture-fp"
    assert entry.scenario_pack_ids == ["public_golden_pack"]
    assert entry.evidence_lane_kinds == ["simulated"]
    assert metrics.sample_count == 2
    assert metrics.schema_failure_rate == 0.5
    assert metrics.healing_count == 2
    assert metrics.json_validity_rate == 0.5
    assert metrics.tool_call_validity_rate == 1.0
    assert metrics.grounding_failure_rate == 0.5
    assert metrics.citation_faithfulness_failure_rate == 0.5
    assert metrics.disagreement_rate == 0.5
    assert metrics.latency_ms_avg == 150.0
    assert metrics.cost_usd_total == 0.0
    assert metrics.context_pressure_max == 0.85
    assert metrics.provider_error_rate == 0.5
    assert metrics.selected_variant_quality_avg == 0.68


def test_ledger_sanitizes_credentials_and_hidden_answers() -> None:
    ledger = build_provider_model_quality_ledger(
        [_observation(scenario_pack_id="hidden_holdout")],
        generated_at=NOW,
        hidden_answer_tokens={"HIDDEN_HOLDOUT_ANSWER"},
    )

    key = provider_model_evidence_key(
        provider="simulated",
        model_id="policyos-sim-v1",
        model_fingerprint="fixture-fp",
    )
    rendered = json.dumps(ledger.model_dump(mode="json"), sort_keys=True)

    assert key in ledger.entries_by_key
    assert ledger.entries_by_key[key].evidence_key == key
    assert "sk-never-leak" not in rendered
    assert "HIDDEN_HOLDOUT_ANSWER" not in rendered
    assert "operator_note" in rendered


def test_default_production_models_need_recent_quality_evidence() -> None:
    thresholds = ProviderModelQualityThresholds(
        review_schema_failure_rate=0.20,
        demote_schema_failure_rate=0.40,
        review_selected_variant_quality=0.75,
        demote_selected_variant_quality=0.60,
        block_provider_error_rate=0.50,
    )
    ledger = build_provider_model_quality_ledger(
        [
            _observation(model_fingerprint="good-fp", selected_variant_quality=0.93),
            _observation(
                model_fingerprint="review-fp",
                context_pressure=0.93,
                selected_variant_quality=0.70,
            ),
            _observation(
                model_fingerprint="demote-fp",
                schema_valid=False,
                json_valid=False,
                grounding_valid=False,
                citation_faithfulness_valid=False,
                provider_error_code="provider_timeout",
                selected_variant_quality=0.40,
            ),
            _observation(
                model_fingerprint="stale-fp",
                observed_at=NOW - timedelta(days=30),
            ),
        ],
        default_model_choices=[
            DefaultProductionModelChoice(
                provider="simulated",
                model_id="policyos-sim-v1",
                model_fingerprint="good-fp",
                usage="policy_drafting",
            ),
            DefaultProductionModelChoice(
                provider="simulated",
                model_id="policyos-sim-v1",
                model_fingerprint="review-fp",
                usage="policy_drafting",
            ),
            DefaultProductionModelChoice(
                provider="simulated",
                model_id="policyos-sim-v1",
                model_fingerprint="demote-fp",
                usage="policy_drafting",
            ),
            DefaultProductionModelChoice(
                provider="simulated",
                model_id="policyos-sim-v1",
                model_fingerprint="stale-fp",
                usage="policy_drafting",
            ),
            DefaultProductionModelChoice(
                provider="simulated",
                model_id="missing-model",
                model_fingerprint="missing-fp",
                usage="policy_drafting",
            ),
        ],
        generated_at=NOW,
        thresholds=thresholds,
        max_evidence_age_days=14,
    )

    reviews = {review.model_fingerprint: review for review in ledger.default_model_reviews}

    assert reviews["good-fp"].action == "approve"
    assert reviews["review-fp"].action == "require_review"
    assert "context_pressure" in reviews["review-fp"].reasons
    assert reviews["demote-fp"].action == "demote"
    assert reviews["stale-fp"].action == "block_production_approval"
    assert "quality_evidence_stale" in reviews["stale-fp"].reasons
    assert reviews["missing-fp"].action == "block_production_approval"
    assert "quality_evidence_missing" in reviews["missing-fp"].reasons


def test_confounded_live_provider_sample_cannot_demote_default_model() -> None:
    ledger = build_provider_model_quality_ledger(
        [
            _observation(
                lane_kind="quarantined_live",
                schema_valid=False,
                json_valid=False,
                grounding_valid=False,
                citation_faithfulness_valid=False,
                provider_error_code="provider_timeout",
                selected_variant_quality=0.20,
                system_confounded=True,
                confounding_signal="upstream_evidence_spine_incomplete",
                upstream_spine_blocker_refs=[
                    "quality_evidence/scenario_contract_propagation_graph.json#/findings/0",
                    "quality_evidence/semantic_binding_ledger.json#/issues/0",
                ],
            )
        ],
        default_model_choices=[
            DefaultProductionModelChoice(
                provider="simulated",
                model_id="policyos-sim-v1",
                model_fingerprint="fixture-fp",
                usage="policy_drafting",
            )
        ],
        generated_at=NOW,
    )

    key = provider_model_evidence_key(
        provider="simulated",
        model_id="policyos-sim-v1",
        model_fingerprint="fixture-fp",
    )
    entry = ledger.entries_by_key[key]
    review = ledger.default_model_reviews[0]

    assert entry.metrics.sample_count == 1
    assert entry.metrics.system_confounded_sample_count == 1
    assert entry.metrics.decision_sample_count == 0
    assert entry.drift_action == "require_review"
    assert "system_confounded_samples_excluded" in entry.drift_reasons
    assert "controlled_evidence_bound_task_required" in entry.drift_reasons
    assert review.action == "require_review"
    assert "system_confounded_samples_excluded" in review.reasons
    assert review.action != "demote"
    assert ledger.summary["status"] == "warn"
    assert ledger.summary["system_confounded_observations"] == 1


def test_model_comparisons_use_scenario_pack_ids_without_hidden_answer_leakage() -> None:
    ledger = build_provider_model_quality_ledger(
        [
            _observation(
                provider="provider-a",
                model_id="model-a",
                model_fingerprint="fp-a",
                scenario_pack_id="hidden_holdout",
                selected_variant_quality=0.83,
            ),
            _observation(
                provider="provider-b",
                model_id="model-b",
                model_fingerprint="fp-b",
                scenario_pack_id="hidden_holdout",
                selected_variant_quality=0.91,
            ),
        ],
        generated_at=NOW,
        hidden_answer_tokens={"HIDDEN_HOLDOUT_ANSWER"},
    )

    comparison = compare_provider_models(ledger, scenario_pack_id="hidden_holdout")
    rendered = json.dumps(comparison.model_dump(mode="json"), sort_keys=True)

    assert comparison.scenario_pack_id == "hidden_holdout"
    assert [row.provider for row in comparison.rankings] == ["provider-b", "provider-a"]
    assert comparison.rankings[0].selected_variant_quality_avg == 0.91
    assert "HIDDEN_HOLDOUT_ANSWER" not in rendered
    assert "hidden_answer" not in rendered


def test_mixed_scenario_aggregate_cannot_impersonate_a_single_pack() -> None:
    held_out = _observation(scenario_pack_id="held-out", selected_variant_quality=0.1)
    demo = _observation(scenario_pack_id="demo", selected_variant_quality=0.9)
    ledger = build_provider_model_quality_ledger([held_out, demo], generated_at=NOW)
    with pytest.raises(ValueError, match="provider_quality_pack_aggregate_not_separable"):
        compare_provider_models(ledger, scenario_pack_id="held-out")
    selected = build_provider_model_quality_ledger([held_out], generated_at=NOW)
    result = compare_provider_models(selected, scenario_pack_id="held-out")
    assert result.rankings[0].sample_count == 1
    assert result.rankings[0].selected_variant_quality_avg == 0.1


@pytest.mark.parametrize("observed", [None, {}])
def test_controlled_observation_never_supplies_its_own_answer(observed) -> None:
    observation = build_controlled_grounding_observation(
        provider="local",
        model_id="fixture",
        model_fingerprint="fp",
        sample_index=0,
        grounding_refs=observed,
        raw_evidence={
            "observed_grounding_refs": controlled_grounding_task().required_evidence_refs
        },
    )
    assert observation.raw_evidence["observed_grounding_refs"] == {}
    assert not observation.schema_valid
    assert not observation.grounding_valid
    assert not observation.citation_faithfulness_valid


@pytest.mark.parametrize("case", ["repeat", "wrong_task", "missing_refs", "wrong_request"])
def test_controlled_replay_withholds_unreconciled_votes(case) -> None:
    model = {"provider": "local", "model_id": "candidate", "model_fingerprint": "observed"}
    rows = [_controlled_observation(**model, sample_index=index) for index in range(3)]
    last = rows[-1]
    if case == "repeat":
        rows[-1] = rows[0]
    elif case == "wrong_task":
        rows[-1] = last.model_copy(update={"scenario_id": "different-task"})
    else:
        evidence = dict(last.raw_evidence)
        if case == "missing_refs":
            evidence.pop("observed_grounding_refs")
        else:
            evidence["request_fingerprint"] = rows[0].request_fingerprint
        rows[-1] = last.model_copy(update={"raw_evidence": evidence})
    ledger = build_provider_model_quality_ledger(rows, generated_at=NOW)
    assert ledger.entries[0].metrics.decision_sample_count < 3
    assert ledger.entries[0].drift_action != "approve"
    comparison = build_controlled_provider_model_comparison(
        rows,
        candidate_models=[model],
        default_model_choice={**model, "usage": "draft"},
        generated_at=NOW,
    )
    assert comparison.rows[0].sample_count < 3
    assert comparison.default_model_gate["action"] == "block_production_approval"
    assert comparison.summary["status"] == "fail"


def test_controlled_comparison_uses_the_selected_task_when_pack_name_is_reused() -> None:
    model = {"provider": "local", "model_id": "fixture", "model_fingerprint": "fp"}
    task = controlled_grounding_task().model_copy(
        update={"task_id": "custom-v2", "norm_ref": "sha256:" + "a" * 64}
    )
    rows = [
        build_controlled_grounding_observation(
            **model,
            sample_index=index,
            task=task,
            grounding_refs=task.required_evidence_refs,
            observed_at=NOW,
        )
        for index in range(3)
    ]
    args = {"candidate_models": [model], "default_model_choice": {**model, "usage": "draft"}}
    selected = build_controlled_provider_model_comparison(rows, task=task, generated_at=NOW, **args)
    other = build_controlled_provider_model_comparison(rows, generated_at=NOW, **args)
    assert selected.rows[0].sample_count == 3
    assert selected.summary["status"] == "pass"
    assert selected.default_model_gate["authority_effect"] == "none"
    assert other.rows[0].sample_count == 0
    assert other.default_model_gate["action"] == "block_production_approval"


def test_controlled_grounding_task_carries_one_frozen_ref_per_evidence_axis() -> None:
    task = controlled_grounding_task()

    assert task.task_id == CONTROLLED_GROUNDING_TASK_ID
    assert task.scenario_pack_id == DEFAULT_CONTROLLED_GROUNDING_SCENARIO_PACK_ID
    assert set(task.required_evidence_refs) == {
        "data_ref",
        "norm_ref",
        "method_ref",
        "claim_ref",
    }
    for value in task.required_evidence_refs.values():
        assert value.startswith("sha256:")


def test_controlled_model_comparison_blocks_default_promotion_before_three_samples() -> None:
    qwen = {
        "provider": "gonka_proxy",
        "model_id": "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
        "model_fingerprint": "qwen-controlled-fp",
    }
    kimi = {
        "provider": "gonka_proxy",
        "model_id": "moonshotai/Kimi-K2.6",
        "model_fingerprint": "kimi-controlled-fp",
    }
    observations = [
        _controlled_observation(**qwen, sample_index=0),
        _controlled_observation(**qwen, sample_index=1),
        *[_controlled_observation(**kimi, sample_index=index) for index in range(3)],
    ]

    comparison = build_controlled_provider_model_comparison(
        observations,
        candidate_models=[qwen, kimi],
        default_model_choice={
            **qwen,
            "usage": "policy_drafting",
        },
        generated_at=NOW,
    )

    qwen_row = next(row for row in comparison.rows if row.model_id == qwen["model_id"])
    assert comparison.summary["status"] == "fail"
    assert qwen_row.sample_count == 2
    assert comparison.default_model_gate["action"] == "block_production_approval"
    assert "controlled_sample_count_below_minimum" in comparison.default_model_gate["reasons"]


def test_controlled_model_comparison_records_failures_latency_cost_and_fingerprints() -> None:
    qwen = {
        "provider": "gonka_proxy",
        "model_id": "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
        "model_fingerprint": "qwen-controlled-fp",
    }
    kimi = {
        "provider": "gonka_proxy",
        "model_id": "moonshotai/Kimi-K2.6",
        "model_fingerprint": "kimi-controlled-fp",
    }
    observations = [
        *[
            _controlled_observation(
                **qwen,
                sample_index=index,
                latency_ms=100 + index,
                cost_usd=0.001,
            )
            for index in range(3)
        ],
        _controlled_observation(
            **kimi,
            sample_index=0,
            schema_valid=False,
            grounding_refs={"data_ref": "sha256:" + "0" * 64},
            refusal_detected=True,
            degradation_behavior="fallback_plain_json",
            latency_ms=250,
            cost_usd=0.002,
        ),
        _controlled_observation(**kimi, sample_index=1, latency_ms=200, cost_usd=0.002),
        _controlled_observation(**kimi, sample_index=2, latency_ms=220, cost_usd=0.002),
    ]

    comparison = build_controlled_provider_model_comparison(
        observations,
        candidate_models=[qwen, kimi],
        default_model_choice={
            **qwen,
            "usage": "policy_drafting",
        },
        generated_at=NOW,
        hidden_answer_tokens={"sk-never-leak"},
    )
    rendered = json.dumps(comparison.model_dump(mode="json"), sort_keys=True)
    kimi_row = next(row for row in comparison.rows if row.model_id == kimi["model_id"])
    qwen_row = next(row for row in comparison.rows if row.model_id == qwen["model_id"])

    assert comparison.summary["status"] == "pass"
    assert comparison.default_model_gate["action"] == "approve"
    assert qwen_row.sample_count == 3
    assert qwen_row.request_fingerprints == [
        "sha256:qwen-controlled-fingerprint-0",
        "sha256:qwen-controlled-fingerprint-1",
        "sha256:qwen-controlled-fingerprint-2",
    ]
    assert qwen_row.cost_usd_total == 0.003
    assert kimi_row.sample_count == 3
    assert kimi_row.schema_failure_rate == 0.333333
    assert kimi_row.grounding_failure_rate == 0.333333
    assert kimi_row.refusal_rate == 0.333333
    assert kimi_row.degradation_rate == 0.333333
    assert kimi_row.latency_ms_avg == 223.333333
    assert "sk-never-leak" not in rendered


def test_provider_quality_drift_blocks_production_scorecard_approval() -> None:
    ledger = build_provider_model_quality_ledger(
        [
            _observation(
                schema_valid=False,
                json_valid=False,
                grounding_valid=False,
                citation_faithfulness_valid=False,
                provider_error_code="provider_timeout",
                selected_variant_quality=0.40,
            )
        ],
        default_model_choices=[
            DefaultProductionModelChoice(
                provider="simulated",
                model_id="policyos-sim-v1",
                model_fingerprint="fixture-fp",
                usage="policy_drafting",
            )
        ],
        generated_at=NOW,
    )

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-provider-quality",
        run_id="R_provider_quality",
        execution_status="completed",
        job_payload=_scorecard_job_payload(
            ledger.provider_model_quality_ledger_ref or "sha256:ledger"
        ),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence={
            "normative_evidence": {"status": "pass"},
            "fabric_retrieval_trace": {"status": "pass"},
            "foundry_method_report": {"status": "pass"},
            "policy_grounding_matrix": {"status": "pass"},
            "conflict_check": {"status": "pass"},
            "provider_model_quality_ledger": ledger.model_dump(mode="json"),
        },
    )
    provider_gate = next(
        gate
        for gate in scorecard["quality_gates"]
        if gate["name"] == "provider_model_quality_ledger_passed"
        and gate.get("phase") == "provider_model_quality"
    )

    assert provider_gate["status"] == "fail"
    assert provider_gate["code"] == ("provider_model_quality_default_model_demoted")
    assert scorecard["quality_status"] == "fail"
    assert scorecard["approval_state"] == "quality_failed"
    assert scorecard["approval_eligibility"]["eligible"] is False
    assert (
        "provider_model_quality_default_model_demoted"
        in (scorecard["approval_eligibility"]["reasons"])
    )


def _scorecard_job_payload(provider_model_quality_ledger_ref: str) -> dict[str, object]:
    return {
        "job_id": "job-provider-quality",
        "run_id": "R_provider_quality",
        "state": "completed",
        "progress": {
            "details": {
                "data_snapshot_ref": "sha256:" + "1" * 64,
                "input_bindings_ref": "sha256:" + "2" * 64,
                "registry_bundle_ref": "sha256:" + "3" * 64,
                "quality_report_ref": "sha256:" + "4" * 64,
                "normative_applicability_report_ref": "sha256:" + "5" * 64,
                "fabric_retrieval_trace_ref": "sha256:" + "6" * 64,
                "foundry_method_report_ref": "sha256:" + "7" * 64,
                "policy_grounding_matrix_ref": "sha256:" + "8" * 64,
                "conflict_check_ref": "sha256:" + "9" * 64,
                "provider_model_quality_ledger_ref": provider_model_quality_ledger_ref,
                "llm_model_variants": [
                    {
                        "model_variant_id": "simulated-default",
                        "model": "policyos-sim-v1",
                        "provider": "simulated",
                        "status": "completed",
                        "schema_healing_count": 1,
                        "prompt_tokens": 120,
                        "completion_tokens": 32,
                        "total_tokens": 152,
                        "cost_usd": 0.0,
                    }
                ],
                "run_performance_summary": {"status": "pass"},
            }
        },
    }


def _controlled_observation(
    *,
    provider: str,
    model_id: str,
    model_fingerprint: str,
    sample_index: int,
    schema_valid: bool = True,
    grounding_refs: dict[str, str] | None = None,
    refusal_detected: bool = False,
    degradation_behavior: str | None = None,
    latency_ms: float = 100.0,
    cost_usd: float = 0.001,
) -> ProviderModelQualityObservation:
    request_fingerprint = (
        f"sha256:{'qwen' if 'Qwen' in model_id else 'kimi'}-controlled-fingerprint-{sample_index}"
    )
    return build_controlled_grounding_observation(
        provider=provider,
        model_id=model_id,
        model_fingerprint=model_fingerprint,
        sample_index=sample_index,
        observed_at=NOW,
        grounding_refs=(
            controlled_grounding_task().required_evidence_refs
            if grounding_refs is None
            else grounding_refs
        ),
        schema_valid=schema_valid,
        refusal_detected=refusal_detected,
        degradation_behavior=degradation_behavior,
        request_fingerprint=request_fingerprint,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        raw_evidence={
            "request_fingerprint": request_fingerprint,
            "api_key": "sk-never-leak",
        },
    )


def _quality_probe_inputs():
    from polisyos.core.artifacts import ArtifactID
    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.llm import LLMProducerEvent, LLMProducerOperationBinding

    cases = []
    refs: dict[str, SelectedArtifactRef] = {}
    for index, case_id in enumerate(("positive", "neutral", "negative"), start=1):
        source_digest = sha256(f"synthetic-source-{case_id}".encode()).hexdigest()
        input_digest = sha256(f"synthetic-input-{case_id}".encode()).hexdigest()
        source_ref = f"sha256:{source_digest}"
        cases.append(
            ProviderQualityProbeCase(
                case_id=case_id,
                input_sha256=f"sha256:{input_digest}",
                source_refs=(source_ref,),
            )
        )
        refs[case_id] = SelectedArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex(source_digest),
            kind="test.synthetic.source",
            media_type="application/json",
            manifest_profile_sha256=f"sha256:{index:064x}",
        )
    pack = ProviderQualityProbePack(pack_id="test-three-case-v1", cases=tuple(cases))
    rubric = ProviderQualityRubric(
        rubric_id="rubric-three-outcomes-v1",
        expected_assessments={
            "positive": "supported",
            "neutral": "limited",
            "negative": "blocked",
        },
        max_cost_usd=Decimal("0.01"),
    )

    def bound(
        case_id: str,
        profile_id: str,
        profile_digest: str,
        code: str,
        *,
        response_body: bytes = b"local response",
        run_id: str = "run-01",
    ):
        case = next(case for case in pack.cases if case.case_id == case_id)

        def selected_ref(kind: str, value: str, index: int) -> SelectedArtifactRef:
            digest = sha256(f"{kind}:{value}:{index}".encode()).hexdigest()
            return SelectedArtifactRef(
                artifact_id=ArtifactID.from_sha256_hex(digest),
                kind=kind,
                media_type="application/json",
                manifest_profile_sha256=f"sha256:{digest}",
            )

        binding = LLMProducerOperationBinding(
            operation_ref=selected_ref("test.operation", case_id, 1),
            input_refs=(refs[case_id],),
            input_sha256=case.input_sha256,
            result_schema_ref=selected_ref("test.schema", case_id, 2),
            consumer_ref=selected_ref("test.consumer", case_id, 3),
            permission_ref=selected_ref("test.permission", case_id, 4),
            profile_id=profile_id,
            profile_fingerprint=profile_digest,
            endpoint_fingerprint=f"sha256:{'e' * 64}",
            operation_id=f"{run_id}:quality:{code}:{case_id}",
            spend_identity="quality-test",
        )
        event = LLMProducerEvent(
            event_id=f"event-{sha256(f'{run_id}:{code}:{case_id}'.encode()).hexdigest()[:16]}",
            request_digest=f"{case.input_sha256[7:]}",
            response_digest=sha256(response_body).hexdigest(),
            model="same-visible-model",
            provider="loopback",
            amount=Decimal("0.001"),
            cost_origin="reported",
            operation_binding=binding,
            physical_attempt_id=sha256(f"{run_id}:{profile_id}:{case_id}".encode()).hexdigest()[
                :32
            ],
            physical_payload_sha256=case.input_sha256[7:],
        )
        return case, binding, event

    return pack, rubric, refs, bound


def _profile_selection_scenario(
    *,
    run_id: str = "selection-run",
    semantic_failures: set[tuple[str, str]] | None = None,
    receipt_costs: dict[str, Decimal] | None = None,
    missing_cases: set[tuple[str, str]] | None = None,
):
    pack, rubric, _refs, bound = _quality_probe_inputs()
    profiles = {
        "profile-alpha": "sha256:" + "a" * 64,
        "profile-beta": "sha256:" + "b" * 64,
    }
    schedule, unblind = plan_blinded_provider_quality_trials(
        pack=pack,
        profiles=list(profiles.items()),
        run_id=run_id,
        blinding_salt="provider-selection-synthetic-salt-0123456789",
    )
    selected_profile_pins = {
        (slot.run_id, slot.blind_profile_code): unblind[slot.blind_profile_code]
        for slot in schedule
    }
    failures = semantic_failures or set()
    missing = missing_cases or set()
    costs = receipt_costs or {}
    trials = []
    for slot in schedule:
        profile_id, profile_fingerprint = unblind[slot.blind_profile_code]
        if (profile_id, slot.case_id) in missing:
            continue
        case = next(case for case in pack.cases if case.case_id == slot.case_id)
        assessment = rubric.expected_assessments[slot.case_id]
        if (profile_id, slot.case_id) in failures:
            assessment = "limited" if assessment != "limited" else "supported"
        body = json.dumps(
            {"assessment": assessment, "source_refs": list(case.source_refs)}
        ).encode()
        case, binding, event = bound(
            slot.case_id,
            profile_id,
            profile_fingerprint,
            slot.blind_profile_code,
            response_body=body,
            run_id=run_id,
        )
        trial = evaluate_provider_quality_probe(
            pack=pack,
            rubric=rubric,
            run_id=run_id,
            case_id=slot.case_id,
            blind_profile_code=slot.blind_profile_code,
            binding=binding,
            producer_event=event,
            expected_profile=(profile_id, profile_fingerprint),
            expected_endpoint_fingerprint=binding.endpoint_fingerprint,
            expected_operation_id=slot.operation_id,
            http_status=200,
            response_body=body,
            resolved_source_artifacts={
                case.source_refs[0]: f"synthetic-source-{slot.case_id}".encode()
            },
            latency_ms=15,
        )
        if profile_id in costs:
            trial = ProviderQualityProbeTrial.model_validate(
                trial.model_dump()
                | {
                    "price": "pass",
                    "price_evidence_ref": "sha256:"
                    + sha256(f"receipt:{run_id}:{profile_id}:{slot.case_id}".encode()).hexdigest(),
                    "cost_usd": costs[profile_id],
                }
            )
        trials.append(trial)
    gate_evidence = tuple(
        ProviderProfileSelectionGateEvidence(
            profile_id=profile_id,
            provider="loopback",
            model_id="same-visible-model",
            profile_fingerprint=profile_fingerprint,
            endpoint_fingerprint="sha256:" + "e" * 64,
            purpose="policy_quality_probe",
            verified_capabilities=("json_schema",),
            capability_status="pass",
            capability_provenance="independently_reconciled",
            capability_evidence_ref="sha256:" + "1" * 64,
            grant_status="pass",
            grant_provenance="independently_reconciled",
            grant_purpose="policy_quality_probe",
            grant_evidence_ref="sha256:" + "2" * 64,
            budget_status="pass",
            budget_provenance="independently_reconciled",
            available_budget_usd=Decimal("0.05"),
            budget_evidence_ref="sha256:" + "3" * 64,
        )
        for profile_id, profile_fingerprint in profiles.items()
    )
    rule = ProviderProfileSelectionRule(
        rule_version="quality-selection-test-v1",
        purpose="policy_quality_probe",
        required_capabilities=("json_schema",),
        scenario_pack_id=pack.pack_id,
        scenario_pack_sha256=schedule[0].pack_sha256,
        rubric_id=rubric.rubric_id,
        rubric_sha256=trials[0].rubric_sha256,
        minimum_sample_count=3,
        minimum_quality_score=Decimal("0.60"),
        max_cost_usd=Decimal("0.05"),
    )
    return rule, pack, rubric, gate_evidence, tuple(trials), selected_profile_pins


def test_profile_quality_rubric_separates_structure_source_semantics_and_price() -> None:
    pack, rubric, _refs, bound = _quality_probe_inputs()
    aliases = {
        "profile-alpha": ("sha256:" + "a" * 64, "blind-" + "1" * 20),
        "profile-beta": ("sha256:" + "b" * 64, "blind-" + "2" * 20),
    }
    schedule, unblind = plan_blinded_provider_quality_trials(
        pack=pack,
        profiles=[
            (profile_id, profile_fingerprint)
            for profile_id, (profile_fingerprint, _code) in aliases.items()
        ],
        run_id="run-01",
        blinding_salt="random-retained-by-coordinator-only-0123456789",
    )
    assert len(schedule) == 6
    assert len(unblind) == 2
    assert all(code.startswith("blind-") for code in unblind)
    first_case_codes = [slot.blind_profile_code for slot in schedule if slot.case_id == "positive"]
    next_case_codes = [slot.blind_profile_code for slot in schedule if slot.case_id == "neutral"]
    assert first_case_codes == list(reversed(next_case_codes))

    trials = []
    for slot in schedule:
        profile_id, profile_fingerprint = unblind[slot.blind_profile_code]
        case = next(case for case in pack.cases if case.case_id == slot.case_id)
        source_refs = list(case.source_refs)
        # One profile returns HTTP 200 and valid JSON but switches its source.
        if profile_id == "profile-beta" and slot.case_id == "positive":
            source_refs = ["sha256:" + "f" * 64]
        body = json.dumps(
            {
                "assessment": rubric.expected_assessments[slot.case_id],
                "source_refs": source_refs,
            }
        ).encode()
        case, binding, event = bound(
            slot.case_id,
            profile_id,
            profile_fingerprint,
            slot.blind_profile_code,
            response_body=body,
        )
        trials.append(
            evaluate_provider_quality_probe(
                pack=pack,
                rubric=rubric,
                run_id="run-01",
                case_id=slot.case_id,
                blind_profile_code=slot.blind_profile_code,
                binding=binding,
                producer_event=event,
                expected_profile=(profile_id, profile_fingerprint),
                expected_endpoint_fingerprint=binding.endpoint_fingerprint,
                expected_operation_id=binding.operation_id,
                http_status=200,
                response_body=body,
                resolved_source_artifacts={
                    case.source_refs[0]: f"synthetic-source-{slot.case_id}".encode()
                },
                latency_ms=15,
            )
        )

    priced_trial_index = next(
        index
        for index, trial in enumerate(trials)
        if trial.profile_id == "profile-alpha" and trial.case_id == "positive"
    )
    priced_trial = trials[priced_trial_index]
    trials[priced_trial_index] = ProviderQualityProbeTrial.model_validate(
        priced_trial.model_dump()
        | {
            "price": "pass",
            "price_evidence_ref": "sha256:" + "c" * 64,
            "cost_usd": Decimal("0.002"),
        }
    )
    report = build_blinded_provider_quality_report(
        pack=pack,
        rubric=rubric,
        run_id="run-01",
        assignments=schedule,
        selected_profile_pins=unblind,
        trials=trials,
    )
    assert report.status == "complete"
    assert report.authority_effect == "none"
    assert len(report.rows) == 6
    assert "profile-alpha" not in report.model_dump_json()
    assert "supported" not in report.model_dump_json()
    priced_row = next(
        row for row in report.rows if row.operation_id == trials[priced_trial_index].operation_id
    )
    assert priced_row.price == "pass"
    assert priced_row.price_evidence_ref == "sha256:" + "c" * 64
    assert priced_row.cost_usd == Decimal("0.002")
    assert priced_row.producer_cost_origin == "reported"
    assert priced_row.producer_cost_usd == Decimal("0.001")
    assert priced_trial.profile_id not in report.model_dump_json()
    substituted = next(
        trial
        for trial in trials
        if trial.profile_id == "profile-beta" and trial.case_id == "positive"
    )
    assert substituted.transport == "pass"
    assert substituted.structure == "pass"
    assert substituted.operation_binding == "pass"
    assert substituted.source_binding == "fail"
    assert substituted.semantic == "not_established"
    assert substituted.price == "not_established"
    assert all(trial.response_binding == "pass" for trial in trials)


def test_profile_quality_missing_profile_trial_is_explicitly_not_established() -> None:
    pack, rubric, _refs, _bound = _quality_probe_inputs()
    schedule, unblind = plan_blinded_provider_quality_trials(
        pack=pack,
        profiles=[("profile-never-run", "sha256:" + "a" * 64)],
        run_id="run-missing",
        blinding_salt="another-random-private-salt-0123456789",
    )
    report = build_blinded_provider_quality_report(
        pack=pack,
        rubric=rubric,
        run_id="run-missing",
        assignments=schedule,
        selected_profile_pins=unblind,
        trials=(),
    )
    assert report.status == "not_established"
    assert len(report.rows) == 3
    assert all(row.transport == "not_established" for row in report.rows)
    assert all(row.semantic == "not_established" for row in report.rows)
    assert report.authority_effect == "none"


def test_profile_quality_report_rejects_dropped_profile_or_case_denominators() -> None:
    pack, rubric, _refs, _bound = _quality_probe_inputs()
    schedule, unblind = plan_blinded_provider_quality_trials(
        pack=pack,
        profiles=[
            ("profile-alpha", "sha256:" + "a" * 64),
            ("profile-beta", "sha256:" + "b" * 64),
        ],
        run_id="run-truncated",
        blinding_salt="truncation-check-salt-0123456789-abcdef",
    )
    removed_profile = next(iter(unblind))
    dropped_profile_schedule = tuple(
        slot for slot in schedule if slot.blind_profile_code != removed_profile
    )
    with pytest.raises(ValueError, match="denominator"):
        build_blinded_provider_quality_report(
            pack=pack,
            rubric=rubric,
            run_id="run-truncated",
            assignments=dropped_profile_schedule,
            selected_profile_pins=unblind,
            trials=(),
        )

    dropped_case_schedule = tuple(
        slot
        for slot in schedule
        if not (slot.blind_profile_code == removed_profile and slot.case_id == "positive")
    )
    with pytest.raises(ValueError, match="denominator"):
        build_blinded_provider_quality_report(
            pack=pack,
            rubric=rubric,
            run_id="run-truncated",
            assignments=dropped_case_schedule,
            selected_profile_pins=unblind,
            trials=(),
        )


def test_profile_quality_report_requires_unique_sequence_and_operation_ids() -> None:
    pack, rubric, _refs, _bound = _quality_probe_inputs()
    schedule, unblind = plan_blinded_provider_quality_trials(
        pack=pack,
        profiles=[("profile-alpha", "sha256:" + "a" * 64)],
        run_id="run-unique",
        blinding_salt="sequence-and-operation-id-salt-0123456789",
    )
    duplicate_sequence = tuple(
        slot.model_copy(update={"sequence": 0}) if slot.sequence == 1 else slot for slot in schedule
    )
    with pytest.raises(ValueError, match="sequence"):
        build_blinded_provider_quality_report(
            pack=pack,
            rubric=rubric,
            run_id="run-unique",
            assignments=duplicate_sequence,
            selected_profile_pins=unblind,
            trials=(),
        )

    duplicate_operation = tuple(
        slot.model_copy(update={"operation_id": schedule[0].operation_id})
        if slot.sequence == 1
        else slot
        for slot in schedule
    )
    with pytest.raises(ValueError, match="operation_id"):
        build_blinded_provider_quality_report(
            pack=pack,
            rubric=rubric,
            run_id="run-unique",
            assignments=duplicate_operation,
            selected_profile_pins=unblind,
            trials=(),
        )


def test_profile_selection_exposes_quality_cost_tradeoff_without_weights() -> None:
    rule, pack, rubric, profiles, trials, pins = _profile_selection_scenario(
        semantic_failures={("profile-beta", "negative")},
        receipt_costs={
            "profile-alpha": Decimal("0.01"),
            "profile-beta": Decimal("0.002"),
        },
    )
    decision = select_provider_profile_candidate(
        rule=rule,
        pack=pack,
        rubric=rubric,
        profiles=profiles,
        selected_profile_pins=pins,
        trials=trials,
    )
    assert decision.status == "limited"
    assert decision.composition_status == "contested"
    assert decision.recommended_candidate_profile_id is None
    assert decision.authority_effect == "none"
    alpha = next(row for row in decision.rows if row.profile_id == "profile-alpha")
    beta = next(row for row in decision.rows if row.profile_id == "profile-beta")
    assert alpha.gate_status == beta.gate_status == "pass"
    assert alpha.quality_status == beta.quality_status == "pass"
    assert alpha.price_status == beta.price_status == "pass"
    assert alpha.quality_score == Decimal(1)
    assert beta.quality_score == Decimal(2) / Decimal(3)
    assert alpha.receipt_verified_cost_usd_per_run == Decimal("0.03")
    assert beta.receipt_verified_cost_usd_per_run == Decimal("0.006")
    assert alpha.reported_cost_usd_per_run == Decimal("0.003")
    assert alpha.receipt_verified_max_cost_usd_per_run == Decimal("0.03")

    quality_first = ProviderProfileSelectionRule.model_validate(
        rule.model_dump()
        | {
            "value_priority": "quality_first",
            "value_choice_ref": "sha256:" + "4" * 64,
            "value_choice_provenance": "independently_reconciled",
        }
    )
    quality_decision = select_provider_profile_candidate(
        rule=quality_first,
        pack=pack,
        rubric=rubric,
        profiles=profiles,
        selected_profile_pins=pins,
        trials=trials,
    )
    assert quality_decision.status == "candidate"
    assert quality_decision.composition_status == "complete"
    assert quality_decision.recommended_candidate_profile_id == "profile-alpha"
    assert quality_decision.value_choice_ref == "sha256:" + "4" * 64

    cost_first = ProviderProfileSelectionRule.model_validate(
        rule.model_dump()
        | {
            "value_priority": "cost_first",
            "value_choice_ref": "sha256:" + "5" * 64,
            "value_choice_provenance": "independently_reconciled",
        }
    )
    cost_decision = select_provider_profile_candidate(
        rule=cost_first,
        pack=pack,
        rubric=rubric,
        profiles=profiles,
        selected_profile_pins=pins,
        trials=trials,
    )
    assert cost_decision.status == "candidate"
    assert cost_decision.composition_status == "complete"
    assert cost_decision.recommended_candidate_profile_id == "profile-beta"


def test_profile_selection_preserves_missing_receipt_and_partial_run_as_limited() -> None:
    rule, pack, rubric, profiles, trials, pins = _profile_selection_scenario(
        receipt_costs={"profile-alpha": Decimal("0.01")},
        missing_cases={("profile-beta", "negative")},
    )
    decision = select_provider_profile_candidate(
        rule=rule,
        pack=pack,
        rubric=rubric,
        profiles=profiles,
        selected_profile_pins=pins,
        trials=trials,
    )
    assert decision.status == "limited"
    assert decision.composition_status == "partial"
    assert decision.recommended_candidate_profile_id is None
    beta = next(row for row in decision.rows if row.profile_id == "profile-beta")
    assert beta.quality_status == "not_established"
    assert beta.price_status == "not_established"
    assert beta.complete_sample_count == 0
    assert beta.incomplete_run_count == 1

    missing_receipt_rule, pack, rubric, profiles, trials, pins = _profile_selection_scenario(
        receipt_costs={"profile-alpha": Decimal("0.01")}
    )
    missing_receipt_decision = select_provider_profile_candidate(
        rule=missing_receipt_rule,
        pack=pack,
        rubric=rubric,
        profiles=profiles,
        selected_profile_pins=pins,
        trials=trials,
    )
    assert missing_receipt_decision.status == "limited"
    assert missing_receipt_decision.composition_status == "partial"
    assert missing_receipt_decision.recommended_candidate_profile_id is None
    beta = next(row for row in missing_receipt_decision.rows if row.profile_id == "profile-beta")
    assert beta.quality_status == "pass"
    assert beta.price_status == "not_established"
    assert beta.reported_cost_usd_per_run == Decimal("0.003")
    assert beta.receipt_verified_cost_usd_per_run is None


@pytest.mark.parametrize("remaining", ["all", "alpha_only", "none"])
def test_profile_selection_reconciles_every_pinned_round_after_a_complete_run(remaining) -> None:
    """An absent repeat cannot inherit a previous score or receipt-backed price."""
    costs = {"profile-alpha": Decimal("0.01"), "profile-beta": Decimal("0.002")}
    rule, pack, rubric, profiles, first, pins = _profile_selection_scenario(receipt_costs=costs)
    _, _, _, _, second, more = _profile_selection_scenario(run_id="repeat", receipt_costs=costs)
    observed = tuple(
        trial
        for trial in second
        if remaining == "all" or (remaining == "alpha_only" and trial.profile_id == "profile-alpha")
    )
    decision = select_provider_profile_candidate(
        rule=rule,
        pack=pack,
        rubric=rubric,
        profiles=profiles,
        selected_profile_pins=pins | more,
        trials=first + observed,
    )
    assert decision.authority_effect == "none"
    if remaining == "all":
        assert decision.composition_status == "complete"
        assert decision.recommended_candidate_profile_id == "profile-beta"
    else:
        assert decision.status == "limited"
        assert decision.composition_status == "partial"
        assert decision.recommended_candidate_profile_id is None
    for row in decision.rows:
        missing = remaining == "none" or (
            remaining == "alpha_only" and row.profile_id == "profile-beta"
        )
        assert row.incomplete_run_count == int(missing)
        assert row.complete_sample_count == (3 if missing else 6)
        assert row.quality_status == ("not_established" if missing else "pass")
        assert row.price_status == ("not_established" if missing else "pass")
        assert len(row.price_evidence_refs) == row.complete_sample_count
        assert row.receipt_verified_cost_usd_per_run == 3 * costs[row.profile_id]


def test_profile_selection_rejects_one_physical_attempt_reused_across_slots() -> None:
    rule, pack, rubric, profiles, trials, pins = _profile_selection_scenario(
        receipt_costs={
            "profile-alpha": Decimal("0.01"),
            "profile-beta": Decimal("0.002"),
        }
    )
    valid = select_provider_profile_candidate(
        rule=rule,
        pack=pack,
        rubric=rubric,
        profiles=profiles,
        selected_profile_pins=pins,
        trials=trials,
    )
    assert valid.status == "candidate"

    duplicate_attempt = trials[1].model_copy(
        update={"physical_attempt_id": trials[0].physical_attempt_id}
    )
    duplicated_trials = (trials[0], duplicate_attempt, *trials[2:])
    schedule, unblind = plan_blinded_provider_quality_trials(
        pack=pack,
        profiles=[(profile.profile_id, profile.profile_fingerprint) for profile in profiles],
        run_id="selection-run",
        blinding_salt="provider-selection-synthetic-salt-0123456789",
    )
    report = build_blinded_provider_quality_report(
        pack=pack,
        rubric=rubric,
        run_id="selection-run",
        assignments=schedule,
        selected_profile_pins=unblind,
        trials=duplicated_trials,
    )
    assert report.status == "not_established"
    assert len(report.rows) == len(schedule)

    with pytest.raises(ValueError, match="provider_quality_duplicate_physical_attempt"):
        select_provider_profile_candidate(
            rule=rule,
            pack=pack,
            rubric=rubric,
            profiles=profiles,
            selected_profile_pins=pins,
            trials=duplicated_trials,
        )


def test_profile_selection_excludes_a_known_grant_failure_before_comparison() -> None:
    rule, pack, rubric, profiles, trials, pins = _profile_selection_scenario(
        receipt_costs={
            "profile-alpha": Decimal("0.01"),
            "profile-beta": Decimal("0.002"),
        }
    )
    denied_profiles = tuple(
        ProviderProfileSelectionGateEvidence.model_validate(
            profile.model_dump() | {"grant_status": "fail"}
        )
        if profile.profile_id == "profile-beta"
        else profile
        for profile in profiles
    )
    decision = select_provider_profile_candidate(
        rule=rule,
        pack=pack,
        rubric=rubric,
        profiles=denied_profiles,
        selected_profile_pins=pins,
        trials=trials,
    )
    assert decision.status == "candidate"
    assert decision.composition_status == "complete"
    assert decision.recommended_candidate_profile_id == "profile-alpha"
    beta = next(row for row in decision.rows if row.profile_id == "profile-beta")
    assert beta.grant_status == "fail"
    assert beta.gate_status == "fail"


def test_profile_selection_does_not_trust_unreconciled_grant_or_changed_endpoint() -> None:
    rule, pack, rubric, profiles, trials, pins = _profile_selection_scenario(
        receipt_costs={
            "profile-alpha": Decimal("0.01"),
            "profile-beta": Decimal("0.002"),
        }
    )
    unreconciled_profiles = tuple(
        ProviderProfileSelectionGateEvidence.model_validate(
            profile.model_dump() | {"grant_provenance": "institutionally_supplied"}
        )
        if profile.profile_id == "profile-beta"
        else profile
        for profile in profiles
    )
    unreconciled = select_provider_profile_candidate(
        rule=rule,
        pack=pack,
        rubric=rubric,
        profiles=unreconciled_profiles,
        selected_profile_pins=pins,
        trials=trials,
    )
    assert unreconciled.status == "limited"
    assert unreconciled.composition_status == "partial"
    assert unreconciled.recommended_candidate_profile_id is None
    beta = next(row for row in unreconciled.rows if row.profile_id == "profile-beta")
    assert beta.grant_status == "not_established"
    assert beta.grant_provenance == "institutionally_supplied"

    changed_endpoint_profiles = tuple(
        ProviderProfileSelectionGateEvidence.model_validate(
            profile.model_dump() | {"endpoint_fingerprint": "sha256:" + "f" * 64}
        )
        if profile.profile_id == "profile-beta"
        else profile
        for profile in profiles
    )
    changed_endpoint = select_provider_profile_candidate(
        rule=rule,
        pack=pack,
        rubric=rubric,
        profiles=changed_endpoint_profiles,
        selected_profile_pins=pins,
        trials=trials,
    )
    assert changed_endpoint.status == "limited"
    assert changed_endpoint.composition_status == "partial"
    assert changed_endpoint.recommended_candidate_profile_id is None
    beta = next(row for row in changed_endpoint.rows if row.profile_id == "profile-beta")
    assert beta.quality_status == "not_established"
    assert "quality_profile_or_endpoint_fingerprint_mismatch" in beta.reasons


def test_profile_selection_marks_a_wholly_missing_profile_sample_not_established() -> None:
    rule, pack, rubric, profiles, trials, pins = _profile_selection_scenario(
        receipt_costs={"profile-alpha": Decimal("0.01")},
        missing_cases={
            ("profile-beta", "positive"),
            ("profile-beta", "neutral"),
            ("profile-beta", "negative"),
        },
    )
    decision = select_provider_profile_candidate(
        rule=rule,
        pack=pack,
        rubric=rubric,
        profiles=profiles,
        selected_profile_pins=pins,
        trials=trials,
    )
    assert decision.status == "limited"
    assert decision.composition_status == "partial"
    assert decision.recommended_candidate_profile_id is None
    beta = next(row for row in decision.rows if row.profile_id == "profile-beta")
    assert beta.quality_status == "not_established"
    assert beta.price_status == "not_established"
    assert beta.complete_sample_count == 0
    assert beta.reasons.count("quality_evidence_missing") == 1


def test_profile_selection_rejects_trial_with_substituted_blind_profile_pin() -> None:
    rule, pack, rubric, profiles, trials, pins = _profile_selection_scenario(
        receipt_costs={
            "profile-alpha": Decimal("0.01"),
            "profile-beta": Decimal("0.002"),
        }
    )
    substituted = ProviderQualityProbeTrial.model_validate(
        trials[0].model_dump() | {"blind_profile_code": "blind-" + "f" * 20}
    )
    decision = select_provider_profile_candidate(
        rule=rule,
        pack=pack,
        rubric=rubric,
        profiles=profiles,
        selected_profile_pins=pins,
        trials=(substituted, *trials[1:]),
    )
    assert decision.status == "limited"
    assert decision.composition_status == "partial"
    affected = next(row for row in decision.rows if row.profile_id == substituted.profile_id)
    assert affected.quality_status == "not_established"
    assert "quality_profile_pin_mismatch" in affected.reasons


def test_profile_quality_trial_rejects_version_and_assignment_spoofing() -> None:
    pack, rubric, _refs, bound = _quality_probe_inputs()
    response_body = json.dumps(
        {"assessment": "supported", "source_refs": [pack.cases[0].source_refs[0]]}
    ).encode()
    case, binding, event = bound(
        "positive",
        "profile-alpha",
        "sha256:" + "a" * 64,
        "blind-" + "1" * 20,
        response_body=response_body,
    )
    wrong_event = replace(
        event, operation_binding=binding.model_copy(update={"operation_id": "foreign"})
    )
    trial = evaluate_provider_quality_probe(
        pack=pack,
        rubric=rubric,
        run_id="run-01",
        case_id="positive",
        blind_profile_code="blind-" + "1" * 20,
        binding=binding,
        producer_event=wrong_event,
        expected_profile=("profile-alpha", "sha256:" + "a" * 64),
        expected_endpoint_fingerprint=binding.endpoint_fingerprint,
        expected_operation_id=binding.operation_id,
        http_status=200,
        response_body=response_body,
        resolved_source_artifacts={case.source_refs[0]: b"synthetic-source-positive"},
        latency_ms=10,
    )
    assert trial.transport == "pass"
    assert trial.structure == "pass"
    assert trial.operation_binding == "fail"
    assert trial.source_binding == "fail"
    assert trial.semantic == "not_established"
    with pytest.raises(ValidationError):
        ProviderQualityProbePack(pack_id="missing-negative", cases=tuple(pack.cases[:2]))


def test_profile_quality_rejects_a_substituted_scored_response() -> None:
    pack, rubric, _refs, bound = _quality_probe_inputs()
    body = json.dumps(
        {"assessment": "supported", "source_refs": [pack.cases[0].source_refs[0]]}
    ).encode()
    case, binding, event = bound(
        "positive",
        "profile-alpha",
        "sha256:" + "a" * 64,
        "blind-" + "1" * 20,
        run_id="run-substituted",
    )
    substituted_event = replace(
        event, response_digest=sha256(b"different producer response").hexdigest()
    )
    trial = evaluate_provider_quality_probe(
        pack=pack,
        rubric=rubric,
        run_id="run-substituted",
        case_id="positive",
        blind_profile_code="blind-" + "1" * 20,
        binding=binding,
        producer_event=substituted_event,
        expected_profile=("profile-alpha", "sha256:" + "a" * 64),
        expected_endpoint_fingerprint=binding.endpoint_fingerprint,
        expected_operation_id=binding.operation_id,
        http_status=200,
        response_body=body,
        resolved_source_artifacts={case.source_refs[0]: b"synthetic-source-positive"},
        latency_ms=10,
    )
    assert trial.transport == "pass"
    assert trial.structure == "pass"
    assert trial.response_binding == "fail"
    assert trial.response_sha256 == sha256(body).hexdigest()
    assert trial.producer_response_sha256 == substituted_event.response_digest
    assert trial.semantic == "not_established"


@pytest.mark.asyncio
async def test_blind_probe_runs_three_cases_through_loopback_gateway() -> None:
    from contextlib import nullcontext

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from polisyos.core.artifacts import ArtifactID
    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.llm import LLMProducerOperationBinding
    from polisyos.core.llm.traced_client import TracedLLMClient
    from polisyos.scientist.orchestration.llm.fallback_router import (
        EndpointConfig,
        FallbackRouter,
    )
    from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient
    from polisyos.scientist.orchestration.llm.profiles import ModelProfile
    from polisyos.scientist.orchestration.llm.provider_verification import (
        provider_endpoint_fingerprint,
    )

    model_id = "quality-loopback-v1"
    expected_assessments = {
        "positive": "supported",
        "neutral": "limited",
        "negative": "blocked",
    }
    source_material = {
        case_id: f"synthetic source content for {case_id}".encode()
        for case_id in expected_assessments
    }
    source_refs = {
        case_id: "sha256:" + sha256(material).hexdigest()
        for case_id, material in source_material.items()
    }
    source_selected = {
        case_id: SelectedArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex(source_ref.removeprefix("sha256:")),
            kind="test.provider_quality.source",
            media_type="application/octet-stream",
            manifest_profile_sha256=source_ref,
        )
        for case_id, source_ref in source_refs.items()
    }
    inputs = {
        case_id: {"user": f"Evaluate synthetic {case_id} claim with its supplied source."}
        for case_id in expected_assessments
    }
    requests_seen: list[tuple[str, str]] = []

    async def completion(request: web.Request) -> web.Response:
        payload = await request.json()
        route_code = request.path.split("/")[1]
        prompt = payload["messages"][-1]["content"]
        case_id = next(case for case in expected_assessments if case in prompt)
        requests_seen.append((route_code, case_id))
        observed_ref = source_refs[case_id]
        if route_code == "beta" and case_id == "positive":
            observed_ref = "sha256:" + "f" * 64
        answer = json.dumps(
            {
                "assessment": expected_assessments[case_id],
                "source_refs": [observed_ref],
            }
        )
        return web.json_response(
            {
                "id": f"local-{route_code}-{case_id}",
                "model": model_id,
                "choices": [{"message": {"content": answer}}],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 8,
                    "total_tokens": 20,
                },
            }
        )

    app = web.Application()
    app.router.add_post("/{profile}/v1/chat/completions", completion)
    async with TestServer(app) as server:
        profiles = {
            route_code: ModelProfile(
                profile_id=f"profile_{route_code}",
                display_name="Same visible model",
                provider="loopback",
                model_id=model_id,
                base_url=str(server.make_url(f"/{route_code}/v1")),
            )
            for route_code in ("alpha", "beta")
        }
        cases = []
        for case_id, request in inputs.items():
            preview = GatewayLLMClient(
                base_url=profiles["alpha"].base_url,
                api_key="local-only",
                model=model_id,
                provider_hint="loopback",
                max_retries=0,
            )
            prepared = preview.prepare_cache_request(**request)
            assert prepared.wire_payload is not None
            cases.append(
                ProviderQualityProbeCase(
                    case_id=case_id,
                    input_sha256="sha256:" + sha256(prepared.wire_payload).hexdigest(),
                    source_refs=(source_refs[case_id],),
                )
            )
            await preview.aclose()
        pack = ProviderQualityProbePack(pack_id="loopback-three-case-v1", cases=tuple(cases))
        rubric = ProviderQualityRubric(
            rubric_id="independent-rubric-v1",
            expected_assessments=expected_assessments,
            max_cost_usd=Decimal("0.01"),
        )
        schedule, unblind = plan_blinded_provider_quality_trials(
            pack=pack,
            profiles=[
                (profile.profile_id, profile.verification_fingerprint)
                for profile in profiles.values()
            ],
            run_id="loopback-run",
            blinding_salt="only-kept-by-the-synthetic-test-coordinator",
        )
        trials = []
        for slot in schedule:
            profile_id, profile_fingerprint = unblind[slot.blind_profile_code]
            profile = next(item for item in profiles.values() if item.profile_id == profile_id)
            request = inputs[slot.case_id]
            operation_ref = SelectedArtifactRef(
                artifact_id=ArtifactID.from_sha256_hex("1" * 64),
                kind="test.provider_quality.operation",
                media_type="application/json",
                manifest_profile_sha256="sha256:" + "1" * 64,
            )
            schema_ref = SelectedArtifactRef(
                artifact_id=ArtifactID.from_sha256_hex("2" * 64),
                kind="test.provider_quality.schema",
                media_type="application/json",
                manifest_profile_sha256="sha256:" + "2" * 64,
            )
            consumer_ref = SelectedArtifactRef(
                artifact_id=ArtifactID.from_sha256_hex("3" * 64),
                kind="test.provider_quality.consumer",
                media_type="application/json",
                manifest_profile_sha256="sha256:" + "3" * 64,
            )
            permission_ref = SelectedArtifactRef(
                artifact_id=ArtifactID.from_sha256_hex("4" * 64),
                kind="test.provider_quality.permission",
                media_type="application/json",
                manifest_profile_sha256="sha256:" + "4" * 64,
            )
            case = next(item for item in pack.cases if item.case_id == slot.case_id)
            binding = LLMProducerOperationBinding(
                operation_ref=operation_ref,
                input_refs=(source_selected[slot.case_id],),
                input_sha256=case.input_sha256,
                result_schema_ref=schema_ref,
                consumer_ref=consumer_ref,
                permission_ref=permission_ref,
                profile_id=profile_id,
                profile_fingerprint=profile_fingerprint,
                endpoint_fingerprint=provider_endpoint_fingerprint(profile.base_url),
                operation_id=slot.operation_id,
                spend_identity="synthetic-profile-quality",
            )
            raw = FallbackRouter(
                [
                    EndpointConfig(
                        url=profile.base_url,
                        api_key="local-only",
                        model=model_id,
                        provider_hint="loopback",
                        max_retries=0,
                    )
                ],
                dispatch_admission=lambda dispatch, selected=binding, endpoint=profile.base_url: (
                    nullcontext()
                    if dispatch.operation_binding == selected and dispatch.url == endpoint
                    else pytest.fail("selected profile and physical dispatch diverged")
                ),
                operation_binding=binding,
            )
            traced = TracedLLMClient(
                raw,
                model_name=model_id,
                provider_name="loopback",
                prompt_mode="user",
                producer_operation_binding=binding,
            )
            reply = await traced.generate(**request)
            event = reply.settlement.event
            body = reply.content.encode()
            case_source = source_material[slot.case_id]
            trials.append(
                evaluate_provider_quality_probe(
                    pack=pack,
                    rubric=rubric,
                    run_id="loopback-run",
                    case_id=slot.case_id,
                    blind_profile_code=slot.blind_profile_code,
                    binding=binding,
                    producer_event=event,
                    expected_profile=(profile_id, profile_fingerprint),
                    expected_endpoint_fingerprint=binding.endpoint_fingerprint,
                    expected_operation_id=binding.operation_id,
                    http_status=200,
                    response_body=body,
                    resolved_source_artifacts={source_refs[slot.case_id]: case_source},
                    latency_ms=1,
                )
            )

    report = build_blinded_provider_quality_report(
        pack=pack,
        rubric=rubric,
        run_id="loopback-run",
        assignments=schedule,
        selected_profile_pins=unblind,
        trials=trials,
    )
    assert report.status == "complete"
    assert report.authority_effect == "none"
    assert len(requests_seen) == 6
    assert requests_seen == [
        (unblind[slot.blind_profile_code][0].removeprefix("profile_"), slot.case_id)
        for slot in schedule
    ]
    assert (
        sum(trial.source_binding == "fail" and trial.structure == "pass" for trial in trials) == 1
    )
    assert sum(trial.semantic == "pass" for trial in trials) == 5
    assert all(trial.price == "not_established" for trial in trials)
