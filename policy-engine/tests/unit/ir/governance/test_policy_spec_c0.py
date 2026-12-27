from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from polisyos.ir import CompiledLexIntervention as RootCompiledLexIntervention
from polisyos.ir.governance import CompiledLexIntervention as GovernanceCompiledLexIntervention
from polisyos.ir.governance.policy_spec import (
    CompiledLexIntervention,
    InterventionSpec,
    PolicySpec,
    SyntheticDTRAction,
    SyntheticTemporalAdaptationRule,
    TemporalInterventionSequence,
)
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.ir.governance.selector_expr import SelectorPredicate
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.ir.observation.contracts import IdentificationMode, StrategicResponseChannel


def _target_selector() -> SelectorPredicate:
    return SelectorPredicate(
        field="id",
        operator=SelectorOperator.EQUALS,
        value="all",
    )


def test_legacy_policy_spec_payload_still_validates_unchanged() -> None:
    policy = PolicySpec(
        policy_id="legacy_policy",
        interventions=[
            InterventionSpec(
                intervention_id="tax_cut",
                kind="income_tax",
                target=_target_selector(),
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={"rate": Decimal("0.1")},
            )
        ],
    )

    intervention = policy.interventions[0]
    assert intervention.identification_mode is None
    assert intervention.strategic_response_expected is False
    assert intervention.transmission_channels == []


def test_new_intervention_metadata_round_trips_through_json() -> None:
    spec = InterventionSpec(
        intervention_id="proc_threshold_change",
        kind="procurement_threshold_change",
        target=_target_selector(),
        schedule=ScheduleSpec(start_step=1, duration_steps=3),
        params={"threshold": Decimal("500000")},
        lex_provision_ref="lex.procurement.thresholds.2023",
        target_population_type="public_buyers",
        target_sector_ids=["health"],
        target_region_ids=["UA-30"],
        measurement_expectations={"expected_metric": "procurement_share"},
        identification_mode=IdentificationMode.INTERFERENCE_AWARE,
        strategic_response_expected=True,
        transmission_channels=[
            StrategicResponseChannel.PROCUREMENT_CHANNEL,
            StrategicResponseChannel.COMPLIANCE_CHANNEL,
        ],
    )

    restored = InterventionSpec.model_validate_json(spec.model_dump_json())
    assert restored.model_dump(mode="json") == spec.model_dump(mode="json")


def test_schedule_remains_canonical_timing_surface() -> None:
    spec = InterventionSpec(
        intervention_id="subsidy_rule",
        kind="targeted_subsidy_rule",
        target=_target_selector(),
        schedule=ScheduleSpec(start_step=5, duration_steps=2),
        params={"amount": Decimal("2500")},
    )

    dumped = spec.model_dump(mode="json")
    assert "schedule" in dumped
    assert "activation_date" not in dumped
    assert "deactivation_date" not in dumped


def test_temporal_intervention_sequence_schema_supports_dtr_sequences() -> None:
    sequence = TemporalInterventionSequence(
        sequence_id="ua_proc_seq",
        dynamic_intervention_id="dynamic_procurement_response",
        strategic_response_expected=True,
        transmission_channels=[StrategicResponseChannel.PROCUREMENT_CHANNEL],
        steps=[
            {
                "step_id": "s1",
                "effective_date": "2022-03",
                "intervention_id": "procurement_emergency_rules",
            },
            {
                "step_id": "s2",
                "effective_date": "2023-06",
                "intervention_id": "procurement_threshold_change",
            },
        ],
    )

    assert sequence.identification_mode == IdentificationMode.SEQUENTIAL
    assert len(sequence.steps) == 2


@pytest.mark.parametrize("effective_date", ["2024-13", "2024-00-01", "2024-02-30"])
def test_temporal_intervention_sequence_rejects_impossible_calendar_dates(
    effective_date: str,
) -> None:
    with pytest.raises(ValidationError, match="valid calendar month or date"):
        TemporalInterventionSequence(
            sequence_id="ua_proc_seq",
            dynamic_intervention_id="dynamic_procurement_response",
            steps=[
                {
                    "step_id": "s1",
                    "effective_date": effective_date,
                    "intervention_id": "procurement_emergency_rules",
                }
            ],
        )


def test_temporal_intervention_sequence_orders_month_and_day_precision_dates() -> None:
    with pytest.raises(ValidationError, match="ordered by effective_date"):
        TemporalInterventionSequence(
            sequence_id="ua_proc_seq",
            dynamic_intervention_id="dynamic_procurement_response",
            steps=[
                {
                    "step_id": "s1",
                    "effective_date": "2024-01-15",
                    "intervention_id": "procurement_emergency_rules",
                },
                {
                    "step_id": "s2",
                    "effective_date": "2024-01",
                    "intervention_id": "procurement_threshold_change",
                },
            ],
        )


def test_synthetic_adaptation_rule_has_a_timed_window_and_legacy_dump_stays_unchanged() -> None:
    sequence = TemporalInterventionSequence(
        sequence_id="ua_adaptive_sequence",
        dynamic_intervention_id="dynamic_adaptive_response",
        steps=[
            {
                "step_id": "s7",
                "effective_date": "2024-01-07",
                "intervention_id": "continue_support",
            },
            {
                "step_id": "s8",
                "effective_date": "2024-01-08",
                "intervention_id": "adaptive_support",
                "adaptation_rule": {
                    "rule_id": "support_threshold",
                    "rule_version": "1.0",
                    "observed_metric": "eligible_households",
                    "unit": "households",
                    "comparison": "gte",
                    "threshold": 10,
                    "decision_at": "2024-01-08T08:00:00-05:00",
                    "decision_deadline": "2024-01-08T23:00:00-05:00",
                    "max_signal_age_seconds": 86_400,
                    "on_trigger": {"action_id": "continue", "treatment_assignment": 1},
                    "on_no_trigger": {"action_id": "pause", "treatment_assignment": 0},
                    "on_missing": {"action_id": "hold", "treatment_assignment": 0},
                },
            },
        ],
    )

    assert sequence.steps[1].adaptation_rule == SyntheticTemporalAdaptationRule(
        rule_id="support_threshold",
        rule_version="1.0",
        observed_metric="eligible_households",
        unit="households",
        comparison="gte",
        threshold=10,
        decision_at="2024-01-08T08:00:00-05:00",
        decision_deadline="2024-01-08T23:00:00-05:00",
        max_signal_age_seconds=86_400,
        on_trigger=SyntheticDTRAction(action_id="continue", treatment_assignment=1),
        on_no_trigger=SyntheticDTRAction(action_id="pause", treatment_assignment=0),
        on_missing=SyntheticDTRAction(action_id="hold", treatment_assignment=0),
    )
    legacy = TemporalInterventionSequence(
        sequence_id="ua_legacy_sequence",
        dynamic_intervention_id="dynamic_legacy_response",
        steps=[{"step_id": "s1", "effective_date": "2024-01-01", "intervention_id": "launch"}],
    )
    assert "adaptation_rule" not in legacy.model_dump(mode="json")["steps"][0]

    with pytest.raises(ValidationError, match="decision_deadline_precedes_decision"):
        SyntheticTemporalAdaptationRule(
            rule_id="support_threshold",
            rule_version="1.0",
            observed_metric="eligible_households",
            unit="households",
            comparison="gte",
            threshold=10,
            decision_at="2024-01-08T09:00:00Z",
            decision_deadline="2024-01-08T08:00:00Z",
            max_signal_age_seconds=86_400,
            on_trigger={"action_id": "continue", "treatment_assignment": 1},
            on_no_trigger={"action_id": "pause", "treatment_assignment": 0},
            on_missing={"action_id": "hold", "treatment_assignment": 0},
        )


def test_compiled_intervention_is_one_shared_ir_contract_and_round_trips() -> None:
    compiled = CompiledLexIntervention(
        intervention=InterventionSpec(
            intervention_id="tax_cut",
            kind="income_tax",
            target=_target_selector(),
            schedule=ScheduleSpec(start_step=0, duration_steps=1),
            params={"rate": Decimal("0.1")},
        ),
        metadata={"provision_ref": "lex.tax.article_1"},
    )

    restored = RootCompiledLexIntervention.model_validate_json(compiled.model_dump_json())

    assert RootCompiledLexIntervention is CompiledLexIntervention
    assert GovernanceCompiledLexIntervention is CompiledLexIntervention
    assert restored.model_dump(mode="json") == compiled.model_dump(mode="json")
