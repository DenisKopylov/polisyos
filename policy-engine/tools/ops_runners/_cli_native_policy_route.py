"""Expose candidate native policy routes and paged package reads through the CLI.

Inputs are local request or exact CAS-ref JSON, a caller-provided trust profile,
and explicit bounded-read limits. Outputs are candidate JSON views. Supplied
trust roots and the page reader do not establish publication or source authority.
"""

from __future__ import annotations

import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING, Any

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

    from polisyos.core.artifacts import ArtifactRef, CoreJsonReadLimits
    from polisyos.scientist import PortfolioSweepReport


def add_native_policy_arguments(parser: argparse.ArgumentParser) -> None:
    """Attach request, readback, trust and caller-selected resource inputs."""
    parser.set_defaults(native_policy_route=True)
    parser.add_argument("--cas-root", type=Path, default=Path(".polisyos/cas"))
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--request", type=Path, help="Candidate operation request JSON")
    choice.add_argument("--read", type=Path, help="Exact selected artifact reference JSON")
    parser.add_argument(
        "--trust",
        type=Path,
        required=not parser.prog.endswith("native-package-sweep-page"),
        help="Caller-supplied package trust JSON, required when producing a page",
    )
    parser.add_argument(
        "--read-limits",
        type=Path,
        required=True,
        help="Owner-selected CoreJsonReadLimits JSON for receipt and page reads",
    )
    parser.add_argument(
        "--partial-page-limit",
        type=Path,
        help="Executor-selected ResolvedLimit JSON for partial candidate rows",
    )
    parser.add_argument(
        "--partial-inspection-limit",
        type=Path,
        help="Executor-selected ResolvedLimit JSON for partial subset inspection",
    )
    parser.add_argument(
        "--partial-replay-limit",
        type=Path,
        help="Executor-selected ResolvedLimit JSON for aggregate partial replay",
    )
    add_local_json_input_limits_argument(parser)


def _limits(path: Path, *, args: argparse.Namespace) -> CoreJsonReadLimits:
    from polisyos.core.artifacts import CoreJsonReadLimits

    payload = json.loads(control_json_bytes(args, path))
    if not isinstance(payload, dict):
        raise ValueError("native_policy_cli_read_limits_object_required")
    return CoreJsonReadLimits(**payload)


def _page_view(ref: ArtifactRef, page: PortfolioSweepReport) -> dict[str, Any]:
    cursor = page.next_cursor
    return {
        "page_ref": ref.model_dump(mode="json"),
        "purpose": "candidate_page_only",
        "trust_provenance": "not_applied_to_page_read",
        "coverage": "open_selected_space",
        "verified_evaluation_count": 0,
        "currentness": "not_rechecked_by_page_reader",
        "start_index": page.start_index,
        "inspected_subsets": page.inspected_subsets,
        "total_subsets": page.total_subsets,
        "reported_evaluation_count": page.reported_evaluation_count,
        "search_profile": {
            "profile_id": page.search_profile_id,
            "version": page.search_profile_version,
            "default_limit": page.search_profile_default_limit,
            "applied_limit": page.applied_enumeration_limit,
            "provenance": page.search_profile_provenance,
        },
        "next_cursor": (
            {
                "space_fingerprint": cursor.space_fingerprint,
                "evaluation_basis": cursor.evaluation_basis,
                "next_index": cursor.next_index,
            }
            if cursor is not None
            else None
        ),
        "results": [
            {
                "measure_ids": sorted(row.combination.active_policy_ids),
                "parameter_overrides": dict(row.combination.parameter_overrides),
                "objective_value": row.objective_value,
                "metrics": dict(row.metrics),
            }
            for row in page.all_results
        ],
        "may_not_use_for": [
            "population_effect_authority",
            "independently_verified_resource_capacity",
            "source_rights_admission",
            "publication_authority",
            "policy_recommendation_or_social_ranking",
        ],
    }


def run_native_policy_command(args: argparse.Namespace) -> int:
    """Run a candidate operation or reopen its exact saved CAS reference."""
    with redirect_stdout(sys.stderr):
        from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
        from polisyos.core.contracts import ResolvedLimit
        from polisyos.runtime.quality.native_package_partial import (
            NATIVE_PARTIAL_PAGE_KIND,
            read_native_package_partial_page_raw,
        )
        from polisyos.runtime.quality.native_package_sweep import (
            NativePackageSweepPageRequest,
            NativePackageSweepReconcileRequest,
            NativePolicyRouteRequest,
            execute_native_policy_route,
            persist_native_package_sweep,
            produce_native_package_sweep_page,
            read_native_package_sweep,
            read_native_policy_route,
        )
        from polisyos.runtime.quality.policy_package import PolicyPackageTrust
        from polisyos.scientist import read_portfolio_sweep_page

        args._local_json_input_limits = select_local_json_input_limits(
            getattr(args, "local_json_input_limits", None)
        )
        limits = _limits(args.read_limits, args=args)
        partial_page_limit = (
            ResolvedLimit.model_validate_json(control_json_bytes(args, args.partial_page_limit))
            if args.partial_page_limit is not None
            else None
        )
        partial_inspection_limit = (
            ResolvedLimit.model_validate_json(
                control_json_bytes(args, args.partial_inspection_limit)
            )
            if args.partial_inspection_limit is not None
            else None
        )
        partial_replay_limit = (
            ResolvedLimit.model_validate_json(control_json_bytes(args, args.partial_replay_limit))
            if args.partial_replay_limit is not None
            else None
        )
        command = args.scientist_command
        trust = (
            PolicyPackageTrust.model_validate_json(control_json_bytes(args, args.trust))
            if args.trust is not None
            else None
        )
        if trust is None and (command != "native-package-sweep-page" or args.read is None):
            raise ValueError("native_policy_cli_trust_required_for_selected_operation")
        store = FileSystemCAS(args.cas_root)
        if args.read is not None:
            selected = ArtifactRef.model_validate_json(control_json_bytes(args, args.read))
        elif command == "route-native-policy":
            assert trust is not None
            request = NativePolicyRouteRequest.model_validate_json(
                data_json_bytes(args, args.request)
            )
            selected = execute_native_policy_route(store, request, trust=trust)
        elif command == "native-package-sweep-page":
            assert trust is not None
            page_request = NativePackageSweepPageRequest.model_validate_json(
                data_json_bytes(args, args.request)
            )
            selected = produce_native_package_sweep_page(
                store,
                page_request.selection,
                trust=trust,
                page_size=page_request.page_size,
                inspection_limit=page_request.inspection_limit,
                continuation=page_request.continuation,
                partial_page_limit=partial_page_limit,
                partial_inspection_limit=partial_inspection_limit,
            )
        elif command == "reconcile-native-package-sweep":
            assert trust is not None
            scope = NativePackageSweepReconcileRequest.model_validate_json(
                data_json_bytes(args, args.request)
            )
            selected = persist_native_package_sweep(
                store,
                scope.selection,
                scope.page_refs,
                trust=trust,
                limits=limits,
                partial_page_limit=partial_page_limit,
                partial_inspection_limit=partial_inspection_limit,
                partial_replay_limit=partial_replay_limit,
            )
        else:
            raise ValueError("native_policy_cli_unknown_command")
        if command == "route-native-policy":
            assert trust is not None
            result = read_native_policy_route(store, selected, trust=trust, limits=limits)
            output = result.model_dump(mode="json")
        elif command == "native-package-sweep-page":
            if selected.kind == NATIVE_PARTIAL_PAGE_KIND:
                output = read_native_package_partial_page_raw(store, selected, limits=limits)
            else:
                page = read_portfolio_sweep_page(store, selected, limits=limits)
                output = _page_view(selected, page)
        elif command == "reconcile-native-package-sweep":
            assert trust is not None
            result = read_native_package_sweep(
                store,
                selected,
                trust=trust,
                limits=limits,
                partial_page_limit=partial_page_limit,
                partial_inspection_limit=partial_inspection_limit,
                partial_replay_limit=partial_replay_limit,
            )
            output = result.model_dump(mode="json")
        else:
            raise ValueError("native_policy_cli_unknown_command")
    sys.stdout.write(json.dumps(output, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    return 0
