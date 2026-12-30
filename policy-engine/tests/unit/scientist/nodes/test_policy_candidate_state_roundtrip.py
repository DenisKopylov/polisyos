"""Exercise policy-search state persistence through a real journal branch."""

from __future__ import annotations

import math
import warnings
from decimal import Decimal
from typing import Any

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.ir.governance.policy_spec import InterventionSpec, ParameterSpec, PolicySpec
from polisyos.ir.governance.problem_frame import ObjectiveSpec, ProblemDomain, ProblemFrame
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.ir.governance.selector_expr import SelectorPredicate
from polisyos.ir.kernel.values import MoneyValue
from polisyos.ir.model_layer.model_spec import AssumptionSpec, AssumptionType, ModelSpec
from polisyos.ir.model_layer.types import OptimizationDirection, SelectorOperator
from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.nodes.builtins.planning import run_hierarchical_policy_search as search
from polisyos.scientist.orchestration.engine.protocol import NodeError, NodeOutcome
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.policy_design.phase3 import _candidate_source_inputs_equal
from polisyos.scientist.policy_design.schema import PolicyCandidateSchema


def _bundle() -> TrinityBundle:
    return TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id="candidate_state_problem",
            domain=ProblemDomain.FISCAL,
            objectives=[
                ObjectiveSpec(
                    objective_id="employment_goal",
                    metric_id="employment_rate",
                    direction=OptimizationDirection.MAXIMIZE,
                )
            ],
        ),
        policy_spec=PolicySpec(
            policy_id="candidate_state_policy",
            interventions=[
                InterventionSpec(
                    intervention_id="wage_support",
                    kind="wage_subsidy",
                    target=SelectorPredicate(
                        field="region_code",
                        operator=SelectorOperator.EQUALS,
                        value="UA-30",
                    ),
                    schedule=ScheduleSpec(start_step=0, duration_steps=3),
                    params={"amount": MoneyValue(amount=Decimal("1000"), currency="UAH")},
                )
            ],
            parameters=[
                ParameterSpec(
                    param_id="wage_support_amount",
                    intervention_id="wage_support",
                    param_path="amount",
                    default_value=MoneyValue(amount=Decimal("1000"), currency="UAH"),
                    min_value=MoneyValue(amount=Decimal("500"), currency="UAH"),
                    max_value=MoneyValue(amount=Decimal("2000"), currency="UAH"),
                )
            ],
        ),
        model_spec=ModelSpec(
            model_id="candidate_state_model",
            data_snapshot_ref="sha256:" + "2" * 64,
            assumptions=[
                AssumptionSpec(
                    assumption_id="stable_labor_demand",
                    assumption_type=AssumptionType.PARAMETRIC,
                    description="Labor-demand response remains stable within the horizon.",
                )
            ],
        ),
    )


def _is_json_state_value(value: object) -> bool:
    if value is None or type(value) in (str, bool, int, Decimal):
        return True
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is list:
        return all(_is_json_state_value(item) for item in value)
    if type(value) is dict:
        return all(type(key) is str and _is_json_state_value(item) for key, item in value.items())
    return False


def test_search_staged_candidate_replays_as_json_state_without_serializer_warnings(
    execution_context: Any,
    minimal_state: ExperimentState,
    monkeypatch: Any,
) -> None:
    """The real Stage-B writer leaves a lossless JSON value that survives canonical replay."""
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        _bundle(), candidate_id="candidate_state_roundtrip"
    )
    staged_candidate = PolicyCandidateSchema.model_validate(candidate.model_dump(mode="json"))
    captured: list[ExperimentState] = []
    trinity_ref = ArtifactRef(
        artifact_id=ArtifactID.model_validate("sha256:" + "d" * 64),
        kind="ir.trinity_bundle",
        media_type="application/json",
    )

    def persist_trinity(
        _ctx: Any,
        _bundle: TrinityBundle,
        *,
        state: ExperimentState,
        policy_candidate_ref: ArtifactRef | None = None,
    ) -> ArtifactRef:
        del state, policy_candidate_ref
        return trinity_ref

    def stop_after_stage(_node: Any, _ctx: Any, state: ExperimentState) -> NodeOutcome:
        captured.append(state)
        return NodeOutcome(
            status="fail",
            state=state,
            error=NodeError(code="test.stop_after_candidate_stage", message="captured stage"),
        )

    monkeypatch.setattr(search, "_persist_trinity_bundle", persist_trinity)
    monkeypatch.setattr(search.CompileFoundryNode, "execute", stop_after_stage)

    with warnings.catch_warnings(record=True) as seen_warnings:
        warnings.simplefilter("always")
        result = search._evaluate_candidate_payload(
            execution_context,
            minimal_state,
            candidate_payload=candidate.model_dump(mode="json"),
            context={},
        )
        assert result["status"] == "rejected"
        assert result["blocked_reason"] == "compile_foundry_failed"
        assert len(captured) == 1
        staged = captured[0]
        assert isinstance(staged.params["policy_candidate_schema"], dict)
        python_payload = staged.model_dump(mode="python")
        replay = ExperimentState.model_validate(
            from_canonical_bytes(to_canonical_bytes(python_payload, CanonSpec(forbid_floats=False)))
        )
        assert _candidate_source_inputs_equal(staged, replay)
        restored = PolicyCandidateSchema.model_validate(replay.params["policy_candidate_schema"])
        assert restored.candidate_id == candidate.candidate_id
        stored_amount = restored.trinity_bundle.policy_spec.parameters[0].default_value
        assert type(stored_amount) is dict
        assert stored_amount["currency"] == "UAH"
        assert Decimal(str(stored_amount["amount"])) == Decimal("1000")
        assert restored.candidate_hash() == staged_candidate.candidate_hash()

        altered = replay.model_copy(deep=True)
        altered_payload = dict(altered.params["policy_candidate_schema"])
        altered_payload["candidate_id"] = "candidate_state_altered"
        altered.params["policy_candidate_schema"] = altered_payload
        assert not _candidate_source_inputs_equal(staged, altered)

        assert "policy_candidate_id" not in replay.params
        explicit_null = replay.model_copy(deep=True)
        explicit_null.params["policy_candidate_id"] = None
        assert not _candidate_source_inputs_equal(explicit_null, replay)
        assert _candidate_source_inputs_equal(explicit_null, explicit_null.model_copy(deep=True))

    unexpected = [
        str(item.message)
        for item in seen_warnings
        if "PydanticSerializationUnexpectedValue" in str(item.message)
    ]
    assert not unexpected, "candidate state projection emitted Pydantic serializer warnings"
    assert _is_json_state_value(replay.params["policy_candidate_schema"])
