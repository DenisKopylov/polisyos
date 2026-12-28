"""Connect the local Lex and Scientist package review commands to their owners."""

from __future__ import annotations

import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from tools.ops_runners._local_json_input import (
    add_local_json_input_limits_argument,
    control_json_bytes,
    data_json_bytes,
)
from tools.ops_runners._local_json_input import (
    local_json_input_limits as select_local_json_input_limits,
)

if TYPE_CHECKING:
    import argparse

    from pydantic import BaseModel

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS


def add_review_arguments(
    parser: argparse.ArgumentParser,
    *,
    trusted: bool = True,
    dispatch: Literal["policy_package_review", "policy_lifecycle_review"] = "policy_package_review",
) -> None:
    """Use the same request and exact artifact options for local reviews."""
    parser.set_defaults(**{dispatch: True})
    parser.add_argument("--cas-root", type=Path, default=Path(".polisyos/cas"))
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--request", type=Path, help="Exact review request JSON")
    choice.add_argument("--read", type=Path, help="Selected review artifact ref JSON")
    if trusted:
        parser.add_argument("--trust", type=Path, required=True, help="Local review trust JSON")
    else:
        parser.add_argument(
            "--expected-request", type=Path, help="Pinned request JSON for selected readback"
        )
    if parser.prog.endswith("review-policy-package"):
        parser.add_argument(
            "--reader-request",
            type=Path,
            help="Exact party-signed CAS reader request for a scoped package view",
        )
        parser.add_argument(
            "--portfolio-comparison",
            type=Path,
            help="Selected candidate portfolio comparison ref JSON for the same package",
        )
    if parser.prog.endswith("compare-joint-portfolio"):
        parser.add_argument(
            "--portfolio",
            type=Path,
            help="Candidate portfolio JSON for a new comparison request",
        )
        parser.add_argument(
            "--composition-limit", type=Path, help="Trusted native-participant profile JSON"
        )
        parser.add_argument(
            "--composition-direct-read-limits",
            type=Path,
            help="Owner-selected per-artifact JSON bounds for direct composition reads",
        )
    add_local_json_input_limits_argument(parser)


def _selected_input[Request: BaseModel](
    args: argparse.Namespace, request_type: type[Request]
) -> Request | ArtifactRef:
    from polisyos.core.artifacts import ArtifactRef

    if args.request is not None:
        return request_type.model_validate_json(data_json_bytes(args, args.request))
    return ArtifactRef.model_validate_json(control_json_bytes(args, args.read))


def _verify_source(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.data_forge.read_api.legal import (
        LegalSourceRelationRequest,
        LegalSourceTrust,
        persist_legal_source_relation,
        read_legal_source_relation,
    )

    trust = LegalSourceTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, LegalSourceRelationRequest)
    if isinstance(selected, LegalSourceRelationRequest):
        selected = persist_legal_source_relation(store, selected, trust=trust)
    return read_legal_source_relation(store, selected, trust=trust)


def _review_corpus(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.lex import (
        LegalCorpusReviewRequest,
        LegalCorpusTrust,
        execute_legal_corpus_review,
        read_legal_corpus_review,
    )

    trust = LegalCorpusTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, LegalCorpusReviewRequest)
    if isinstance(selected, LegalCorpusReviewRequest):
        selected = execute_legal_corpus_review(store, selected, trust=trust)
    return read_legal_corpus_review(store, selected, trust=trust)


def _check_action(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.legal_action_applicability import (
        LegalActionApplicabilityRequest,
        LegalActionTrust,
        execute_legal_action_applicability,
        read_legal_action_applicability,
    )

    trust = LegalActionTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, LegalActionApplicabilityRequest)
    if isinstance(selected, LegalActionApplicabilityRequest):
        selected = execute_legal_action_applicability(store, selected, trust=trust)
    return read_legal_action_applicability(store, selected, trust=trust)


def _compare_editions(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.lex import (
        LegalCorpusTrust,
        LegalEditionComparisonRequest,
        compare_legal_editions,
        read_legal_edition_comparison,
    )

    trust = LegalCorpusTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, LegalEditionComparisonRequest)
    if isinstance(selected, LegalEditionComparisonRequest):
        selected = compare_legal_editions(store, selected, trust=trust)
    return read_legal_edition_comparison(store, selected, trust=trust)


def _compare_amendments(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.lex import LegalCorpusTrust
    from polisyos.runtime.quality.legal_amendment_search import (
        LegalAmendmentSearchRequest,
        execute_legal_amendment_search,
        read_legal_amendment_search,
    )

    trust = LegalCorpusTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, LegalAmendmentSearchRequest)
    if isinstance(selected, LegalAmendmentSearchRequest):
        selected = execute_legal_amendment_search(store, selected, trust=trust)
    return read_legal_amendment_search(store, selected, trust=trust)


def _compare_delivery(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.policy_delivery_incidence import (
        PolicyDeliveryRequest,
        execute_policy_delivery_incidence,
        read_policy_delivery_incidence,
    )
    from polisyos.scientist.policy_design import CurrentPolicyTrust

    trust = CurrentPolicyTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, PolicyDeliveryRequest)
    if isinstance(selected, PolicyDeliveryRequest):
        selected = execute_policy_delivery_incidence(store, selected, trust=trust)
    return read_policy_delivery_incidence(store, selected, trust=trust)


def _review_package(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.runtime.quality.policy_package import (
        PolicyPackageMandateRequest,
        PolicyPackageRequest,
        PolicyPackageTrust,
        execute_policy_package,
        persist_mandated_policy_package,
        read_mandated_policy_package,
        read_policy_package,
        read_policy_package_party_view,
        read_policy_package_with_portfolio,
    )

    trust = PolicyPackageTrust.model_validate_json(control_json_bytes(args, args.trust))
    comparison_path = getattr(args, "portfolio_comparison", None)
    if comparison_path is not None and args.reader_request is not None:
        raise ValueError("package_portfolio_comparison_reader_scope_unsupported")
    if args.reader_request is not None and args.request is not None:
        raise ValueError("package_reader_request_requires_selected_package_read")
    if args.request is not None:
        payload = json.loads(data_json_bytes(args, args.request))
        if "source_package_ref" in payload:
            if comparison_path is not None:
                raise ValueError("package_portfolio_comparison_mandate_scope_unsupported")
            mandate_request = PolicyPackageMandateRequest.model_validate(payload)
            selected = persist_mandated_policy_package(store, mandate_request, trust=trust)
            return read_mandated_policy_package(store, selected, trust=trust)
        selected = execute_policy_package(
            store, PolicyPackageRequest.model_validate(payload), trust=trust
        )
    else:
        selected = ArtifactRef.model_validate_json(control_json_bytes(args, args.read))
    if args.reader_request is not None:
        reader_request = ArtifactRef.model_validate_json(
            control_json_bytes(args, args.reader_request)
        )
        return read_policy_package_party_view(store, selected, reader_request, trust=trust)
    if selected.kind == "runtime.quality.mandated_policy_package":
        if comparison_path is not None:
            raise ValueError("package_portfolio_comparison_mandate_scope_unsupported")
        return read_mandated_policy_package(store, selected, trust=trust)
    if comparison_path is not None:
        comparison_ref = ArtifactRef.model_validate_json(control_json_bytes(args, comparison_path))
        return read_policy_package_with_portfolio(store, selected, comparison_ref, trust=trust)
    return read_policy_package(store, selected, trust=trust)


def _compare_joint_portfolio(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.core.artifacts import ArtifactRef, CoreJsonReadLimits
    from polisyos.core.contracts import ResolvedLimit
    from polisyos.ir.loading import PolicyPortfolio
    from polisyos.runtime.quality.design_search_portfolio import (
        JointPortfolioComparisonRequest,
        execute_joint_portfolio_comparison,
        persist_candidate_policy_portfolio,
        read_joint_portfolio_comparison,
    )
    from polisyos.scientist.policy_design import CurrentPolicyTrust

    trust = CurrentPolicyTrust.model_validate_json(control_json_bytes(args, args.trust))
    composition_path = getattr(args, "composition_limit", None)
    composition_limit = (
        ResolvedLimit.model_validate_json(control_json_bytes(args, composition_path))
        if composition_path is not None
        else None
    )
    direct_path = getattr(args, "composition_direct_read_limits", None)
    direct_read_limits = (
        CoreJsonReadLimits(**json.loads(control_json_bytes(args, direct_path)))
        if direct_path
        else None
    )
    if args.request is None:
        if args.portfolio is not None:
            raise ValueError("joint_portfolio_read_cannot_replace_portfolio")
        selected = ArtifactRef.model_validate_json(control_json_bytes(args, args.read))
    else:
        payload = json.loads(data_json_bytes(args, args.request))
        if args.portfolio is not None:
            if "portfolio_ref" in payload:
                raise ValueError("joint_portfolio_ambiguous_portfolio_input")
            candidate = PolicyPortfolio.model_validate_json(data_json_bytes(args, args.portfolio))
            portfolio_ref = persist_candidate_policy_portfolio(store, candidate)
            payload["portfolio_ref"] = portfolio_ref.model_dump(mode="json")
        request = JointPortfolioComparisonRequest.model_validate(payload)
        selected = execute_joint_portfolio_comparison(
            store,
            request,
            trust=trust,
            composition_limit=composition_limit,
            direct_read_limits=direct_read_limits,
        )
    return read_joint_portfolio_comparison(
        store,
        selected,
        trust=trust,
        composition_limit=composition_limit,
        direct_read_limits=direct_read_limits,
    )


def _compare_trajectories(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.policy_trajectory import (
        PolicyTrajectoryRequest,
        PolicyTrajectoryTrust,
        execute_policy_trajectory,
        read_policy_trajectory,
    )

    trust = PolicyTrajectoryTrust.model_validate_json(control_json_bytes(args, args.trust))
    selected = _selected_input(args, PolicyTrajectoryRequest)
    if isinstance(selected, PolicyTrajectoryRequest):
        selected = execute_policy_trajectory(store, selected, trust=trust)
    return read_policy_trajectory(store, selected, trust=trust)


def _recompute_package(args: argparse.Namespace, store: FileSystemCAS) -> BaseModel:
    from polisyos.runtime.quality.package_recompute import (
        PackageRecomputeRequest,
        execute_package_recompute,
        read_package_recompute,
    )

    selected = _selected_input(args, PackageRecomputeRequest)
    if isinstance(selected, PackageRecomputeRequest):
        expected = selected
        selected = execute_package_recompute(store, expected)
    else:
        expected = PackageRecomputeRequest.model_validate_json(
            data_json_bytes(args, args.expected_request)
        )
    return read_package_recompute(store, selected, expected_request=expected)


def run_package_review(args: argparse.Namespace) -> int:
    """Run or reopen the selected review and emit only the owner's JSON readback."""
    from polisyos.core.artifacts import FileSystemCAS

    args._local_json_input_limits = select_local_json_input_limits(
        getattr(args, "local_json_input_limits", None)
    )

    store = FileSystemCAS(args.cas_root)
    command = args.lex_command if args.command == "lex" else args.scientist_command
    with redirect_stdout(sys.stderr):
        match command:
            case "verify-source-relation":
                result = _verify_source(args, store)
            case "review-corpus":
                result = _review_corpus(args, store)
            case "check-action-applicability":
                result = _check_action(args, store)
            case "compare-legal-editions":
                result = _compare_editions(args, store)
            case "compare-legal-amendments":
                result = _compare_amendments(args, store)
            case "compare-policy-delivery":
                result = _compare_delivery(args, store)
            case "review-policy-package":
                result = _review_package(args, store)
            case "compare-joint-portfolio":
                result = _compare_joint_portfolio(args, store)
            case "compare-policy-trajectories":
                result = _compare_trajectories(args, store)
            case "recompute-policy-package":
                result = _recompute_package(args, store)
            case _:
                raise ValueError(f"Unknown package review command: {command}")
    sys.stdout.write(result.model_dump_json(indent=2) + "\n")
    return 0
