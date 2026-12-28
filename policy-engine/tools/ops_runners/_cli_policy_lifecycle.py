"""Serve selected rollout and lifecycle reviews through their owning producers."""

from __future__ import annotations

import sys
from contextlib import redirect_stdout
from typing import TYPE_CHECKING

from tools.ops_runners._cli_policy_package import _selected_input
from tools.ops_runners._local_json_input import (
    control_json_bytes,
)
from tools.ops_runners._local_json_input import (
    local_json_input_limits as select_local_json_input_limits,
)

if TYPE_CHECKING:
    import argparse

    from pydantic import BaseModel

    from polisyos.core.artifacts import FileSystemCAS


def _compare_rollouts(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.rollout_evaluation import (
        RolloutEvaluationRequest,
        RolloutEvaluationTrust,
        execute_rollout_evaluation,
        read_rollout_evaluation,
    )

    trust = RolloutEvaluationTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, RolloutEvaluationRequest)
    if isinstance(selected, RolloutEvaluationRequest):
        selected = execute_rollout_evaluation(store, selected, trust=trust)
    return read_rollout_evaluation(store, selected, trust=trust)


def _review_study(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.study_protocol import (
        StudyProtocolRequest,
        StudyProtocolTrust,
        execute_study_protocol,
        read_study_protocol,
    )

    trust = StudyProtocolTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, StudyProtocolRequest)
    if isinstance(selected, StudyProtocolRequest):
        selected = execute_study_protocol(store, selected, trust=trust)
    return read_study_protocol(store, selected, trust=trust)


def _review_events(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.institutional_event_intake import (
        InstitutionalEventIntakeRequest,
        InstitutionalEventTrust,
        execute_institutional_event_intake,
        read_institutional_event_intake,
    )

    trust = InstitutionalEventTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, InstitutionalEventIntakeRequest)
    if isinstance(selected, InstitutionalEventIntakeRequest):
        selected = execute_institutional_event_intake(store, selected, trust=trust)
    return read_institutional_event_intake(store, selected, trust=trust)


def _review_signatures(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.published_signature_currentness import (
        PublishedSignatureCurrentnessRequest,
        PublishedSignatureCurrentnessTrust,
        execute_published_signature_currentness,
        read_published_signature_currentness,
    )

    trust = PublishedSignatureCurrentnessTrust.model_validate_json(
        control_json_bytes(args, args.trust)
    )
    selected = _selected_input(args, PublishedSignatureCurrentnessRequest)
    if isinstance(selected, PublishedSignatureCurrentnessRequest):
        selected = execute_published_signature_currentness(store, selected, trust=trust)
    return read_published_signature_currentness(store, selected, trust=trust)


def _review_revision(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.decision_basis_reissue import (
        DecisionBasisReissueRequest,
        DecisionBasisReissueTrust,
        execute_decision_basis_reissue,
        read_decision_basis_reissue,
    )

    trust = DecisionBasisReissueTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, DecisionBasisReissueRequest)
    if isinstance(selected, DecisionBasisReissueRequest):
        selected = execute_decision_basis_reissue(store, selected, trust=trust)
    return read_decision_basis_reissue(store, selected, trust=trust)


def _review_confirmatory_feedback(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.confirmatory_feedback import (
        ConfirmatoryFeedbackRequest,
        ConfirmatoryFeedbackTrust,
        execute_confirmatory_feedback,
        read_confirmatory_feedback,
    )

    trust = ConfirmatoryFeedbackTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, ConfirmatoryFeedbackRequest)
    if isinstance(selected, ConfirmatoryFeedbackRequest):
        selected = execute_confirmatory_feedback(store, selected, trust=trust)
    return read_confirmatory_feedback(store, selected, trust=trust)


def _evaluate_holdout(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.sealed_diagnosis import (
        DiagnosisHoldoutRequest,
        DiagnosisHoldoutTrust,
        execute_diagnosis_holdout,
        read_diagnosis_holdout,
    )

    trust = DiagnosisHoldoutTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, DiagnosisHoldoutRequest)
    if isinstance(selected, DiagnosisHoldoutRequest):
        selected = execute_diagnosis_holdout(store, selected, trust=trust)
    return read_diagnosis_holdout(store, selected, trust=trust)


def _explore_policy_outcomes(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.exploratory_monitoring import (
        ExploratoryMonitoringRequest,
        ExploratoryMonitoringTrust,
        execute_exploratory_monitoring,
        read_exploratory_monitoring,
    )

    trust = ExploratoryMonitoringTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, ExploratoryMonitoringRequest)
    if isinstance(selected, ExploratoryMonitoringRequest):
        selected = execute_exploratory_monitoring(store, selected, trust=trust)
    return read_exploratory_monitoring(store, selected, trust=trust)


def _review_world_learning(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.world_learning import (
        WorldLearningRequest,
        WorldLearningTrust,
        execute_world_learning,
        read_world_learning,
    )

    trust = WorldLearningTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, WorldLearningRequest)
    if isinstance(selected, WorldLearningRequest):
        selected = execute_world_learning(store, selected, trust=trust)
    return read_world_learning(store, selected, trust=trust)


def _review_execution_handoff(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.execution_handoff import (
        ExecutionHandoffRequest,
        ExecutionHandoffTrust,
        apply_execution_handoff,
        read_execution_handoff,
    )

    trust = ExecutionHandoffTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, ExecutionHandoffRequest)
    if isinstance(selected, ExecutionHandoffRequest):
        return apply_execution_handoff(store, selected, trust=trust)
    return read_execution_handoff(store, selected, trust=trust)


def run_lifecycle_review(args: argparse.Namespace) -> int:
    """Execute or reopen an exact selected review and return its typed JSON projection."""
    from polisyos.core.artifacts import FileSystemCAS

    args._local_json_input_limits = select_local_json_input_limits(
        getattr(args, "local_json_input_limits", None)
    )
    store = FileSystemCAS(args.cas_root)
    with redirect_stdout(sys.stderr):
        match args.scientist_command:
            case "compare-policy-rollouts":
                result = _compare_rollouts(args, store)
            case "review-study-protocol":
                result = _review_study(args, store)
            case "review-institutional-events":
                result = _review_events(args, store)
            case "review-signature-currentness":
                result = _review_signatures(args, store)
            case "review-decision-revision":
                result = _review_revision(args, store)
            case "review-confirmatory-feedback":
                result = _review_confirmatory_feedback(args, store)
            case "evaluate-diagnosis-holdout":
                result = _evaluate_holdout(args, store)
            case "explore-policy-outcomes":
                result = _explore_policy_outcomes(args, store)
            case "review-world-learning":
                result = _review_world_learning(args, store)
            case "review-execution-handoff":
                result = _review_execution_handoff(args, store)
            case _:
                raise ValueError(f"Unknown policy lifecycle command: {args.scientist_command}")
    sys.stdout.write(result.model_dump_json(indent=2) + "\n")
    return 0
