"""Run or reopen an N6 design search under an operator-selected growth scope."""

from __future__ import annotations

import json
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

if TYPE_CHECKING:
    import argparse

    from pydantic import BaseModel


class _N6DesignSearchRequest:
    """Accept the unchanged legacy request or a scoped expanded request."""

    @classmethod
    def model_validate_json(cls, payload: str | bytes | bytearray) -> Any:
        from polisyos.runtime.quality.design_search_portfolio import (
            DesignSearchRequest,
            ExpandedDesignSearchRequest,
        )

        try:
            return DesignSearchRequest.model_validate_json(payload)
        except ValidationError as exc:
            errors = exc.errors()
            if (
                len(errors) == 1
                and errors[0].get("type") == "too_long"
                and tuple(errors[0].get("loc", ())) == ("programs",)
            ):
                return ExpandedDesignSearchRequest.model_validate_json(payload)
            raise


def read_design_search_n6(args: argparse.Namespace) -> BaseModel:
    """Execute or read the selected design search inside its owner scope.

    The operator profile and Core JSON limits are supplied as separate local
    files. The profile is never inferred from the request or registry. The
    owner scope surrounds request parsing, N6 registry reads, execution, and
    result readback.
    """
    from polisyos.core.artifacts import ArtifactRef, CoreJsonReadLimits
    from polisyos.core.contracts import ResolvedLimit
    from polisyos.runtime.quality.candidate_mechanism_growth import (
        CandidateMechanismExpansionProfile,
        candidate_mechanism_expansion_scope,
    )
    from polisyos.runtime.quality.design_search_portfolio import (
        execute_design_search_portfolio,
        read_design_search_portfolio,
    )
    from polisyos.scientist.policy_design import CurrentPolicyTrust
    from tools.ops_runners.runtime_cli import _selected_scientist_comparison

    profile_path = getattr(args, "candidate_expansion_profile", None)
    limits_path = getattr(args, "candidate_expansion_read_limits", None)
    if profile_path is None or limits_path is None:
        raise ValueError("candidate_expansion_profile_and_read_limits_required_together")

    profile = CandidateMechanismExpansionProfile.model_validate_json(profile_path.read_bytes())
    read_limits = CoreJsonReadLimits(**json.loads(limits_path.read_bytes()))
    trust = CurrentPolicyTrust.model_validate_json(args.trust.read_bytes())
    composition_path = getattr(args, "composition_limit", None)
    composition_limit = (
        ResolvedLimit.model_validate_json(composition_path.read_bytes())
        if composition_path is not None
        else None
    )
    direct_path = getattr(args, "composition_direct_read_limits", None)
    direct_read_limits = (
        CoreJsonReadLimits(**json.loads(direct_path.read_bytes())) if direct_path else None
    )

    with candidate_mechanism_expansion_scope(profile, read_limits):
        return _selected_scientist_comparison(
            args.cas_root,
            args.request,
            args.read,
            _N6DesignSearchRequest,
            ArtifactRef,
            partial(
                execute_design_search_portfolio,
                trust=trust,
                composition_limit=composition_limit,
                direct_read_limits=direct_read_limits,
            ),
            partial(
                read_design_search_portfolio,
                trust=trust,
                composition_limit=composition_limit,
                direct_read_limits=direct_read_limits,
            ),
        )
