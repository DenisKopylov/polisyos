"""Public causal transport engine module API."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from enum import Enum
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, RootModel, ValidationError

from polisyos.ir import CanonSpec, ContextProfile, ProofBundle, to_canonical_bytes
from polisyos.ir.analytics.causal_capabilities import (
    CausalBackendId,
    CausalCapabilityContract,
    CausalIdentificationFamily,
)
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    EdgeMark,
    GraphType,
    _FrozenDict,
    _FrozenList,
    graph_content_sha256,
)
from polisyos.ir.analytics.privacy_transportability import (
    TransportPrivacyContext,
    apply_transport_privacy_context,
)
from polisyos.ir.analytics.transportability import (
    PAGIdentificationPolicy,
    SelectionDiagram,
    SNodeRole,
    StratificationVariable,
    TransportabilityCandidateInputBindingV1,
    TransportabilityCandidateMemberEvaluationV1,
    TransportabilityCandidateReasonV1,
    TransportabilityCandidateSolverOutcomeV1,
    TransportabilityResult,
    TransportabilityStatus,
    TransportFormula,
    TransportMode,
    build_selection_diagram,
    transportability_candidate_query_sha256,
)
from polisyos.ir.registry import CausalGraphModelRef

from .capabilities import build_causal_capability_contract
from .full_transport_bridge import (
    Y0_SURROGATE_DATA_PROFILE_ABSENT,
    normalize_transport_formula,
)
from .pag_member_family import (
    PROFILE_ID as PAG_MEMBER_PROFILE_ID,
)
from .pag_member_family import (
    PROFILE_REVISION as PAG_MEMBER_PROFILE_REVISION,
)
from .pag_member_family import (
    PAGAdmittedMember,
    PAGBackendIdentity,
    PAGMemberFamilyCoverage,
    PAGMemberFamilyResult,
    PAGMemberFamilyStatus,
    PAGProposalDisposition,
)
from .transport_bounds import TargetPopulationTransportProfile, transport_bounds

_NON_ADJUDICATIVE_TRANSPORT_REFUSALS = frozenset(
    {
        "partial_graph_completion_semantics_not_established",
        "pag_identification_policy_invalid",
        "unsupported_static_admg_profile",
        "causal_graph_profile_invalid",
        "causal_graph_type_not_supported",
    }
)

_VALID_SOLVER_MODES: frozenset[str] = frozenset(
    {"auto", "simplified", "symbolic", "symbolic_y0", "symbolic_r", "full_auto"}
)


def solve_transportability(
    *,
    selection_diagram: SelectionDiagram,
    query_treatment: str,
    query_outcome: str,
    solver_mode: str = "auto",
    allow_degraded_transport: bool = False,
    pag_identification_policy: PAGIdentificationPolicy | str | None = None,
    pag_max_dag_samples: int = 100,
    pag_threshold: float = 0.5,
    pag_seed: int = 0,
    capability_contract: CausalCapabilityContract | None = None,
    privacy_context: TransportPrivacyContext | None = None,
    surrogate_data_profile: object = Y0_SURROGATE_DATA_PROFILE_ABSENT,
    target_population_profile: TargetPopulationTransportProfile | None = None,
) -> TransportabilityResult:
    """Solve a scalar transportability query against a selection diagram.

    The solver validates the supplied graph profile before selecting an
    identification path. Unsupported or incomplete cases remain typed
    outcomes rather than being reported as an identified result. Any result
    is conditional on the declared graph and inputs; this function does not
    discover or verify real-world causal structure, establish that target data
    or assumptions hold, or authorize a policy recommendation.

    Args:
        selection_diagram: Caller-supplied graph and population-selection nodes
            for the query.
        query_treatment: Canonical treatment variable in the diagram.
        query_outcome: Canonical outcome variable in the diagram.
        solver_mode: Solver route to use, such as ``auto``, ``symbolic``, or
            ``full_auto``.
        allow_degraded_transport: Whether the selected route may try its
            declared degraded fallback.
        pag_identification_policy: Optional policy for PAG/CPDAG identification
            candidates.
        pag_max_dag_samples: Maximum sampled completions for probabilistic PAG
            handling.
        pag_threshold: Support threshold used by probabilistic PAG handling.
        pag_seed: Seed for reproducible PAG completion sampling.
        capability_contract: Optional contract describing available causal
            backends.
        privacy_context: Optional privacy constraints applied to the result.
        surrogate_data_profile: Caller-declared Y0 surrogate-data profile, or
            the typed absent sentinel.
        target_population_profile: Optional joint-cell profile with candidate
            per-stratum effects and target population-weight bounds.

    Returns:
        A typed ``TransportabilityResult`` describing the selected computation
        or its bounded/unsupported outcome.
    """
    mode = _normalize_solver_mode(solver_mode)
    selection_diagram, malformed_graph_refusal = validate_scalar_graph_selection_diagram(
        selection_diagram,
        treatment=query_treatment,
        outcome=query_outcome,
        solver_mode=mode,
        privacy_context=privacy_context,
    )
    if malformed_graph_refusal is not None:
        return malformed_graph_refusal
    assert selection_diagram is not None

    # Direct solver callers receive the same detached, typed snapshot as registered
    # dispatchers. The graph gate and every downstream backend consume this object.
    graph_admission_refusal = scalar_graph_admission_refusal(
        selection_diagram=selection_diagram,
        treatment=query_treatment,
        outcome=query_outcome,
        solver_mode=mode,
        pag_identification_policy=pag_identification_policy,
        privacy_context=privacy_context,
    )
    if graph_admission_refusal is not None:
        return graph_admission_refusal

    contract = capability_contract or build_causal_capability_contract()
    trace = [
        f"solver_mode:{mode}",
        f"capability_fingerprint:{contract.dependency_fingerprint}",
        f"allow_degraded_transport:{str(bool(allow_degraded_transport)).lower()}",
    ]
    if target_population_profile is not None:
        try:
            profile_payload = (
                target_population_profile.model_dump(mode="json")
                if isinstance(target_population_profile, TargetPopulationTransportProfile)
                else target_population_profile
            )
            population_profile = TargetPopulationTransportProfile.model_validate(profile_payload)
        except (TypeError, ValueError, ValidationError) as exc:
            return _finalize_transport_result(
                _target_population_profile_refusal(
                    diagram=selection_diagram,
                    treatment=query_treatment,
                    outcome=query_outcome,
                    trace=[*trace, "target_population_profile:invalid"],
                    reason=f"target_population_profile_invalid:{type(exc).__name__}",
                ),
                privacy_context=privacy_context,
            )
        profile_mismatch = (
            population_profile.query_treatment != query_treatment
            or population_profile.query_outcome != query_outcome
            or population_profile.source_context_id != selection_diagram.source_context.context_id
            or population_profile.target_context_id != selection_diagram.target_context.context_id
            or population_profile.source_graph_sha256
            != graph_content_sha256(selection_diagram.base_graph)
        )
        if profile_mismatch:
            return _finalize_transport_result(
                _target_population_profile_refusal(
                    diagram=selection_diagram,
                    treatment=query_treatment,
                    outcome=query_outcome,
                    trace=[*trace, "target_population_profile:binding_mismatch"],
                    reason="target_population_profile_binding_mismatch",
                ),
                privacy_context=privacy_context,
            )
        if not set(population_profile.dimensions).issubset(selection_diagram.base_graph.nodes):
            return _finalize_transport_result(
                _target_population_profile_refusal(
                    diagram=selection_diagram,
                    treatment=query_treatment,
                    outcome=query_outcome,
                    trace=[*trace, "target_population_profile:effect_modifier_not_in_graph"],
                    reason="target_population_profile_effect_modifiers_not_in_graph",
                ),
                privacy_context=privacy_context,
            )
        trace.append("target_population_profile:query_context_and_graph_bound")
        population_result = _run_bounds_only(
            diagram=selection_diagram,
            treatment=query_treatment,
            outcome=query_outcome,
            trace=trace,
            target_population_profile=population_profile,
        )
        return _finalize_transport_result(
            population_result,
            privacy_context=privacy_context,
        )
    if (
        mode not in {"symbolic_y0", "full_auto"}
        and not selection_diagram.s_nodes
        and _should_use_probabilistic_pag_path(
            selection_diagram=selection_diagram,
            pag_identification_policy=pag_identification_policy,
        )
    ):
        pag_result = _run_simplified_legacy(
            diagram=selection_diagram,
            treatment=query_treatment,
            outcome=query_outcome,
            trace=[*trace, "family:direct_via_pag_probabilistic"],
            pag_identification_policy=pag_identification_policy,
            pag_max_dag_samples=pag_max_dag_samples,
            pag_threshold=pag_threshold,
            pag_seed=pag_seed,
        )
        if pag_result is not None:
            return _finalize_transport_result(
                pag_result,
                privacy_context=privacy_context,
            )
    if not selection_diagram.s_nodes and mode not in {
        "symbolic_y0",
        "symbolic_r",
        "full_auto",
    }:
        return _finalize_transport_result(
            _direct_result(
                diagram=selection_diagram,
                treatment=query_treatment,
                outcome=query_outcome,
                engine="simplified_legacy",
                trace=[*trace, "family:direct"],
            ),
            privacy_context=privacy_context,
        )
    for backend_id in _backend_order(mode, allow_degraded_transport=allow_degraded_transport):
        trace.append(f"backend_attempt:{backend_id.value}")
        if backend_id is CausalBackendId.BOUNDS_ONLY:
            result = _run_bounds_only(
                diagram=selection_diagram,
                treatment=query_treatment,
                outcome=query_outcome,
                trace=trace,
            )
            if result is not None:
                return _finalize_transport_result(
                    result,
                    privacy_context=privacy_context,
                )
            continue
        if backend_id is CausalBackendId.SIMPLIFIED_LEGACY:
            if selection_diagram.s_nodes:
                source_law = _s_admissibility_source_law_result(
                    diagram=selection_diagram,
                    treatment=query_treatment,
                    outcome=query_outcome,
                    trace=trace,
                )
                if source_law is not None:
                    return _finalize_transport_result(
                        source_law,
                        privacy_context=privacy_context,
                    )
                selected_variables = {node.target_variable for node in selection_diagram.s_nodes}
                if selection_diagram.base_graph.graph_type is GraphType.ADMG:
                    refusal = _s_admissibility_refusal(
                        diagram=selection_diagram,
                        treatment=query_treatment,
                        outcome=query_outcome,
                        reason="admg_selection_fallback_requires_s_admissibility",
                        trace=trace,
                        s_admissibility="recomputed_false",
                    )
                    return _finalize_transport_result(
                        refusal,
                        privacy_context=privacy_context,
                    )
                if {query_treatment, query_outcome} & selected_variables:
                    refusal = _s_admissibility_refusal(
                        diagram=selection_diagram,
                        treatment=query_treatment,
                        outcome=query_outcome,
                        reason="query_variable_is_selection_target",
                        trace=trace,
                        s_admissibility="recomputed_false",
                    )
                    return _finalize_transport_result(
                        refusal,
                        privacy_context=privacy_context,
                    )
            result = _run_simplified_legacy(
                diagram=selection_diagram,
                treatment=query_treatment,
                outcome=query_outcome,
                trace=trace,
                pag_identification_policy=pag_identification_policy,
                pag_max_dag_samples=pag_max_dag_samples,
                pag_threshold=pag_threshold,
                pag_seed=pag_seed,
            )
            if result is not None:
                return _finalize_transport_result(
                    result,
                    privacy_context=privacy_context,
                )
            continue

        backend = contract.backend(backend_id)
        if backend is None or not backend.available:
            trace.append(
                f"backend_unavailable:{backend_id.value}:{backend.disabled_reason if backend else 'missing'}"
            )
            continue
        required_family = (
            CausalIdentificationFamily.TRSO
            if selection_diagram.s_nodes
            else CausalIdentificationFamily.DIRECT
        )
        if required_family not in backend.supported_families:
            from .symbolic_identify import _unsupported_symbolic_result

            limitation = _unsupported_symbolic_result(
                diagram=selection_diagram,
                treatment=query_treatment,
                outcome=query_outcome,
                trace=[*trace, f"backend_selected:{backend_id.value}"],
                backend_name=backend_id.value,
                reason=f"backend_family_not_supported:{backend_id.value}:{required_family.value}",
                metadata={
                    "backend_requested": backend_id.value,
                    "backend_call_attempted": False,
                    "backend_call_established": False,
                    "required_family": required_family.value,
                    "gate_predicates": {"backend_family_support": "recomputed"},
                },
            )
            return _finalize_transport_result(limitation, privacy_context=privacy_context)
        result = _run_symbolic_backend(
            backend_id=backend_id,
            diagram=selection_diagram,
            treatment=query_treatment,
            outcome=query_outcome,
            trace=trace,
            surrogate_data_profile=surrogate_data_profile,
        )
        if result is not None:
            return _finalize_transport_result(
                result,
                privacy_context=privacy_context,
            )

    return _finalize_transport_result(
        TransportabilityResult(
            query=f"P*({query_outcome}|do({query_treatment}))",
            status=TransportabilityStatus.UNSUPPORTED,
            transport_mode=TransportMode.NONE,
            base_confidence=0.0,
            context_distance_penalty=0.0,
            data_availability_penalty=0.0,
            final_confidence=0.0,
            algorithm_version="trso_v2",
            identification_engine="none",
            identification_trace=trace + ["transport_engine:unsupported"],
            unsupported_reason="transport_engine_exhausted_backends",
            metadata={
                "backend_call_attempted": False,
                "backend_call_established": False,
                "gate_predicates": {"backend_operation_result": "not_established"},
            },
            warnings=["All configured transport backends were exhausted without identification."],
            source_context_id=selection_diagram.source_context.context_id,
            target_context_id=selection_diagram.target_context.context_id,
        ),
        privacy_context=privacy_context,
    )


class TransportCandidateMemberBindingError(ValueError):
    """Reject a PAG member whose fresh inputs or selected refs do not bind exactly."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


_CANDIDATE_MEMBER_RELATION_ID = "transportability.pag.no_selection.member_selection_diagrams"
_CANDIDATE_MEMBER_RELATION_REVISION = "1"
_CANDIDATE_MEMBER_CANON = CanonSpec(forbid_floats=False, sort_keys=True, exclude_none=False)


def _candidate_member_sha256(value: object) -> str:
    """Hash a snapshotted candidate binding with the shared IR canonical profile."""
    return hashlib.sha256(to_canonical_bytes(value, _CANDIDATE_MEMBER_CANON)).hexdigest()


def _candidate_member_snapshot(value: object, model_type: type[Any], reason: str) -> Any:
    """Revalidate an exact live model through its declared fields and detach it."""
    if type(value) is not model_type:
        raise TransportCandidateMemberBindingError(reason)
    try:
        return _snapshot_typed_model(value, model_type)
    except (TypeError, ValueError, ValidationError):
        raise TransportCandidateMemberBindingError(reason) from None


def _candidate_member_require(condition: bool, reason: str) -> None:
    """Raise a typed refusal when a recomputed input binding is false."""
    if not condition:
        raise TransportCandidateMemberBindingError(reason)


def _candidate_member_error(
    member: PAGAdmittedMember,
    member_graph_ref: CausalGraphModelRef,
    reason_code: str,
    error_type: str,
) -> TransportabilityCandidateMemberEvaluationV1:
    """Retain a solver failure without claiming a completed result."""
    return TransportabilityCandidateMemberEvaluationV1(
        member_sha256=member.member_sha256,
        member_graph_ref=member_graph_ref,
        disposition="error",
        reason=TransportabilityCandidateReasonV1(
            code=reason_code,
            detail=f"Existing transport solver did not produce a bound result ({error_type}).",
        ),
    )


def evaluate_pag_member_candidate(
    *,
    family: PAGMemberFamilyResult,
    member: PAGAdmittedMember,
    source_graph: CausalGraphModel,
    source_context: ContextProfile,
    target_context: ContextProfile,
    selection_diagram: SelectionDiagram,
    member_graph_ref: CausalGraphModelRef,
    persisted_member_graph: CausalGraphModel,
    inputs: TransportabilityCandidateInputBindingV1,
    solver_mode: str,
    allow_degraded_transport: bool,
    capability_contract: CausalCapabilityContract,
    privacy_context: TransportPrivacyContext | None = None,
) -> TransportabilityCandidateMemberEvaluationV1:
    """Evaluate one validated no-selection PAG member through the existing solver.

    The caller owns bounded generation, fresh selected-profile CAS reads, lineage,
    and persistence. This helper rechecks the bindings and rebuilds the member
    diagram from fresh contexts before retaining the complete solver outcome.
    """
    try:
        family = _candidate_member_snapshot(
            family, PAGMemberFamilyResult, "candidate_member_family_not_canonical"
        )
        member = _candidate_member_snapshot(
            member, PAGAdmittedMember, "candidate_member_not_canonical"
        )
        source_graph = _candidate_member_snapshot(
            source_graph, CausalGraphModel, "candidate_member_source_graph_not_canonical"
        )
        source_context = _candidate_member_snapshot(
            source_context, ContextProfile, "candidate_member_source_context_not_canonical"
        )
        target_context = _candidate_member_snapshot(
            target_context, ContextProfile, "candidate_member_target_context_not_canonical"
        )
        selection_diagram = _candidate_member_snapshot(
            selection_diagram, SelectionDiagram, "candidate_member_diagram_not_canonical"
        )
        member_graph_ref = _candidate_member_snapshot(
            member_graph_ref, CausalGraphModelRef, "candidate_member_ref_not_canonical"
        )
        persisted_member_graph = _candidate_member_snapshot(
            persisted_member_graph,
            CausalGraphModel,
            "candidate_member_persisted_graph_not_canonical",
        )
        inputs = _candidate_member_snapshot(
            inputs, TransportabilityCandidateInputBindingV1, "candidate_member_inputs_not_canonical"
        )
        capability_contract = _candidate_member_snapshot(
            capability_contract,
            CausalCapabilityContract,
            "candidate_member_capability_contract_not_canonical",
        )
        if privacy_context is not None:
            privacy_context = _candidate_member_snapshot(
                privacy_context,
                TransportPrivacyContext,
                "candidate_member_privacy_context_not_canonical",
            )

        family_is_complete = (
            family.status is PAGMemberFamilyStatus.COMPLETED
            and family.coverage is PAGMemberFamilyCoverage.FINITE_ENDPOINT_ASSIGNMENT_SPACE_COMPLETE
            and family.counts.unattempted_proposals == "0"
        )
        proposal_ordinals_are_prefix = tuple(row.ordinal for row in family.proposals) == tuple(
            range(family.counts.proposals_attempted)
        )
        has_admitted_member_prefix = (
            bool(family.members)
            and family.counts.admitted == len(family.members)
            and family.counts.admitted > 0
            and proposal_ordinals_are_prefix
        )
        family_is_budget_limited = (
            family.status is PAGMemberFamilyStatus.BUDGET_EXHAUSTED
            and family.coverage is PAGMemberFamilyCoverage.NOT_ESTABLISHED
            and family.reason_code is not None
            and family.counts.validation_incomplete == 0
        )
        incomplete_rows = tuple(
            row
            for row in family.proposals
            if row.disposition is PAGProposalDisposition.VALIDATION_INCOMPLETE
        )
        family_has_incomplete_oracle_prefix = (
            family.status is PAGMemberFamilyStatus.VALIDATION_INCOMPLETE
            and family.coverage is PAGMemberFamilyCoverage.NOT_ESTABLISHED
            and family.reason_code is not None
            and len(incomplete_rows) == 1
            and family.proposals
            and family.proposals[-1] is incomplete_rows[0]
            and incomplete_rows[0].reason_code == family.reason_code
        )
        family_is_valid_partial_prefix = has_admitted_member_prefix and (
            family_is_budget_limited or family_has_incomplete_oracle_prefix
        )
        _candidate_member_require(
            family_is_complete or family_is_valid_partial_prefix,
            "candidate_member_family_not_complete",
        )
        _candidate_member_require(
            family.profile_id == PAG_MEMBER_PROFILE_ID
            and family.profile_revision == PAG_MEMBER_PROFILE_REVISION,
            "candidate_member_profile_not_registered",
        )
        _candidate_member_require(
            type(family.backend_identity) is PAGBackendIdentity
            and family.backend_identity.schema_version == "2",
            "candidate_member_backend_identity_not_current",
        )
        source_sha256 = graph_content_sha256(source_graph)
        _candidate_member_require(
            source_graph.graph_type is GraphType.PAG
            and inputs.graph_type is GraphType.PAG
            and family.source_graph_sha256 == source_sha256
            and inputs.graph_sha256 == source_sha256,
            "candidate_member_source_graph_content_mismatch",
        )
        _candidate_member_require(
            inputs.graph_ref.manifest_profile_sha256 is not None,
            "candidate_member_source_ref_profile_missing",
        )
        _candidate_member_require(
            member_graph_ref.manifest_profile_sha256 is not None,
            "candidate_member_selected_profile_missing",
        )
        _candidate_member_require(
            member in family.members,
            "candidate_member_not_in_validated_family",
        )
        _candidate_member_require(
            member.graph.graph_type in {GraphType.DAG, GraphType.ADMG},
            "candidate_member_graph_kind_not_resolved",
        )
        member_sha256 = graph_content_sha256(member.graph)
        persisted_sha256 = graph_content_sha256(persisted_member_graph)
        _candidate_member_require(
            member_sha256 == member.member_sha256
            and persisted_sha256 == member.member_sha256
            and member.graph.model_dump(mode="json")
            == persisted_member_graph.model_dump(mode="json"),
            "candidate_member_graph_content_mismatch",
        )
        proposals = [row for row in family.proposals if row.ordinal == member.proposal_ordinal]
        _candidate_member_require(
            len(proposals) == 1
            and proposals[0].disposition is PAGProposalDisposition.ADMITTED
            and proposals[0].member_sha256 == member.member_sha256
            and proposals[0].assignment_sha256 == member.assignment_sha256,
            "candidate_member_proposal_binding_mismatch",
        )
        _candidate_member_require(
            inputs.query_sha256
            == transportability_candidate_query_sha256(inputs.query_treatment, inputs.query_outcome)
            and inputs.query_treatment in persisted_member_graph.nodes
            and inputs.query_outcome in persisted_member_graph.nodes,
            "candidate_member_query_binding_mismatch",
        )
        _candidate_member_require(
            source_context.context_id == inputs.source_context_id
            and target_context.context_id == inputs.target_context_id
            and _candidate_member_sha256(source_context.model_dump(mode="json"))
            == inputs.source_context_sha256
            and _candidate_member_sha256(target_context.model_dump(mode="json"))
            == inputs.target_context_sha256,
            "candidate_member_context_binding_mismatch",
        )
        relation = inputs.model_plan_relation
        relation_payload = {
            "relation_id": _CANDIDATE_MEMBER_RELATION_ID,
            "revision": _CANDIDATE_MEMBER_RELATION_REVISION,
            "graph_ref": inputs.graph_ref.model_dump(mode="json"),
            "graph_type": inputs.graph_type.value,
            "graph_sha256": inputs.graph_sha256,
            "query_treatment": inputs.query_treatment,
            "query_outcome": inputs.query_outcome,
            "query_sha256": inputs.query_sha256,
            "source_context_id": inputs.source_context_id,
            "source_context_sha256": inputs.source_context_sha256,
            "target_context_id": inputs.target_context_id,
            "target_context_sha256": inputs.target_context_sha256,
            "profile_id": family.profile_id,
            "profile_revision": family.profile_revision,
        }
        _candidate_member_require(
            relation is not None
            and inputs.selection_diagram_sha256 is None
            and relation.relation_id == _CANDIDATE_MEMBER_RELATION_ID
            and relation.revision == _CANDIDATE_MEMBER_RELATION_REVISION
            and relation.content_sha256 == _candidate_member_sha256(relation_payload),
            "candidate_member_model_plan_relation_mismatch",
        )
        _candidate_member_require(
            type(solver_mode) is str
            and solver_mode in _VALID_SOLVER_MODES
            and type(allow_degraded_transport) is bool,
            "candidate_member_solver_options_invalid",
        )
        expected_diagram = build_selection_diagram(
            source_context, target_context, persisted_member_graph
        )
        _candidate_member_require(
            selection_diagram.model_dump(mode="json") == expected_diagram.model_dump(mode="json"),
            "candidate_member_selection_diagram_mismatch",
        )
    except TransportCandidateMemberBindingError:
        raise
    except Exception:
        raise TransportCandidateMemberBindingError(
            "candidate_member_input_binding_invalid"
        ) from None

    expected_query = f"P*({inputs.query_outcome}|do({inputs.query_treatment}))"
    try:
        result = solve_transportability(
            selection_diagram=expected_diagram,
            query_treatment=inputs.query_treatment,
            query_outcome=inputs.query_outcome,
            solver_mode=solver_mode,
            allow_degraded_transport=allow_degraded_transport,
            pag_identification_policy=None,
            pag_max_dag_samples=1,
            pag_threshold=0.5,
            pag_seed=0,
            capability_contract=capability_contract,
            privacy_context=privacy_context,
            surrogate_data_profile=Y0_SURROGATE_DATA_PROFILE_ABSENT,
        )
    except Exception as exc:
        return _candidate_member_error(
            member, member_graph_ref, "candidate_member_solver_error", type(exc).__name__
        )

    if (
        type(result) is not TransportabilityResult
        or result.query != expected_query
        or result.source_context_id != inputs.source_context_id
        or result.target_context_id != inputs.target_context_id
    ):
        return _candidate_member_error(
            member, member_graph_ref, "candidate_member_solver_output_invalid", "binding_or_type"
        )
    try:
        outcome = TransportabilityCandidateSolverOutcomeV1.from_result(
            result, query_sha256=inputs.query_sha256
        )
        return TransportabilityCandidateMemberEvaluationV1(
            member_sha256=member.member_sha256,
            member_graph_ref=member_graph_ref,
            disposition="completed",
            outcome=outcome,
        )
    except Exception as exc:
        return _candidate_member_error(
            member, member_graph_ref, "candidate_member_solver_output_invalid", type(exc).__name__
        )


def _finalize_transport_result(
    result: TransportabilityResult,
    *,
    privacy_context: TransportPrivacyContext | None,
) -> TransportabilityResult:
    finalized = apply_transport_privacy_context(result, privacy_context)
    if result.unsupported_reason not in _NON_ADJUDICATIVE_TRANSPORT_REFUSALS:
        return finalized

    # Privacy projections may narrow a supported transport result, but cannot
    # turn an graph-admission limitation into an identified region.
    return finalized.model_copy(
        update={
            "status": TransportabilityStatus.UNSUPPORTED,
            "transport_mode": TransportMode.NONE,
            "transport_formula": None,
            "identified_region": None,
            "base_confidence": result.base_confidence,
            "context_distance_penalty": result.context_distance_penalty,
            "data_availability_penalty": result.data_availability_penalty,
            "final_confidence": result.final_confidence,
            "pag_identification_policy": result.pag_identification_policy,
            "id_confidence_under_pag": result.id_confidence_under_pag,
            "pag_dag_sample_size": result.pag_dag_sample_size,
            "pag_transportable_count": result.pag_transportable_count,
            "unsupported_reason": result.unsupported_reason,
        }
    )


def _is_valid_pag_policy(raw: PAGIdentificationPolicy | str | None) -> bool:
    """Return whether a supplied PAG policy is a recognized typed value."""
    if raw is None:
        return True
    value = raw.value if isinstance(raw, PAGIdentificationPolicy) else raw
    if not isinstance(value, str):
        return False
    try:
        PAGIdentificationPolicy(value)
    except ValueError:
        return False
    return True


def _graph_admission_refusal_result(
    *,
    selection_diagram: SelectionDiagram | None,
    treatment: str,
    outcome: str,
    reason: str,
    trace: list[str],
    source_context_id: str | None = None,
    target_context_id: str | None = None,
) -> TransportabilityResult:
    """Return a typed limitation without claiming identification or non-identification."""
    warning_by_reason = {
        "pag_identification_policy_invalid": (
            "The supplied PAG identification policy is invalid; no default policy was applied."
        ),
        "partial_graph_completion_semantics_not_established": (
            "Transportability for PAG/CPDAG input is not established until completion semantics "
            "are selected and validated."
        ),
        "unsupported_static_admg_profile": (
            "The graph does not meet the existing resolved static ADMG profile; no scalar "
            "identification claim was emitted."
        ),
        "causal_graph_profile_invalid": (
            "The supplied graph does not satisfy canonical graph-profile validation; no scalar "
            "identification claim was emitted."
        ),
        "causal_graph_type_not_supported": (
            "This graph type is not admitted by the scalar transport and identification methods."
        ),
    }
    lagged_count = (
        _lagged_edge_count(selection_diagram.base_graph) if selection_diagram is not None else 0
    )
    temporal_penalty = (
        min(0.3, float(selection_diagram.context_distance) * 0.2)
        if selection_diagram is not None and lagged_count > 0
        else 0.0
    )
    return TransportabilityResult(
        query=f"P*({outcome}|do({treatment}))",
        status=TransportabilityStatus.UNSUPPORTED,
        transport_mode=TransportMode.NONE,
        base_confidence=0.0,
        context_distance_penalty=0.0,
        data_availability_penalty=0.0,
        final_confidence=0.0,
        algorithm_version="trso_v2_scalar_graph_admission_refusal",
        identification_engine="scalar_graph_admission_refusal",
        identification_trace=trace,
        unsupported_reason=reason,
        warnings=[warning_by_reason[reason]],
        source_graph_type=(
            selection_diagram.base_graph.graph_type if selection_diagram is not None else None
        ),
        source_graph_sha256=(
            graph_content_sha256(selection_diagram.base_graph)
            if selection_diagram is not None
            else None
        ),
        assumes_time_stationarity=lagged_count > 0,
        lagged_edge_count=lagged_count,
        temporal_distance_penalty=temporal_penalty,
        source_context_id=(
            source_context_id
            if source_context_id is not None
            else selection_diagram.source_context.context_id
            if selection_diagram is not None
            else "not_established:noncanonical_selection_diagram"
        ),
        target_context_id=(
            target_context_id
            if target_context_id is not None
            else selection_diagram.target_context.context_id
            if selection_diagram is not None
            else "not_established:noncanonical_selection_diagram"
        ),
    )


def validate_scalar_graph_selection_diagram(
    raw_diagram: Any,
    *,
    treatment: str,
    outcome: str,
    solver_mode: str,
    privacy_context: TransportPrivacyContext | None = None,
) -> tuple[SelectionDiagram | None, TransportabilityResult | None]:
    """Parse a selection diagram and type-refuse malformed graph profiles.

    Graphs that fail canonical IR validation cannot enter an algorithm merely
    because they were supplied as a mapping instead of a preconstructed model.
    Other malformed selection-diagram fields retain their ordinary validation
    error; this adapter only projects the rejected graph into the existing typed
    scalar-admission limitation.
    """
    if isinstance(raw_diagram, SelectionDiagram) and type(raw_diagram) is not SelectionDiagram:
        trace = [
            f"solver_mode:{solver_mode}",
            "graph_type:noncanonical_selection_diagram_object",
            "graph_profile:causal_graph_profile_invalid",
            "graph_admission_gate:refused:causal_graph_profile_invalid",
        ]
        result = _graph_admission_refusal_result(
            selection_diagram=None,
            treatment=treatment,
            outcome=outcome,
            reason="causal_graph_profile_invalid",
            trace=trace,
        )
        return None, _finalize_transport_result(result, privacy_context=privacy_context)

    try:
        parsed_diagram = SelectionDiagram.model_validate(raw_diagram)
        admitted_diagram = _snapshot_typed_model(parsed_diagram, SelectionDiagram)
        graph_reason, graph_type_label, canonical_graph = _canonical_scalar_graph_refusal(
            admitted_diagram.base_graph
        )
        if canonical_graph is None:
            trace = [
                f"solver_mode:{solver_mode}",
                f"graph_type:{graph_type_label}",
                f"graph_profile:{graph_reason or 'causal_graph_profile_invalid'}",
                f"graph_admission_gate:refused:{graph_reason or 'causal_graph_profile_invalid'}",
            ]
            result = _graph_admission_refusal_result(
                selection_diagram=None,
                treatment=treatment,
                outcome=outcome,
                reason=graph_reason or "causal_graph_profile_invalid",
                trace=trace,
            )
            return None, _finalize_transport_result(result, privacy_context=privacy_context)
        diagram_fields = object.__getattribute__(admitted_diagram, "__dict__")
        diagram_payload = {
            field_name: diagram_fields[field_name] for field_name in SelectionDiagram.model_fields
        }
        diagram_payload["base_graph"] = canonical_graph
        admitted_diagram = _snapshot_typed_model(
            SelectionDiagram.model_validate(diagram_payload), SelectionDiagram
        )
        return admitted_diagram, None
    except _NoncanonicalSelectionSnapshotError:
        trace = [
            f"solver_mode:{solver_mode}",
            "graph_type:not_established:noncanonical_selection_diagram_fields",
            "graph_profile:causal_graph_profile_invalid",
            "graph_admission_gate:refused:causal_graph_profile_invalid",
        ]
        result = _graph_admission_refusal_result(
            selection_diagram=None,
            treatment=treatment,
            outcome=outcome,
            reason="causal_graph_profile_invalid",
            trace=trace,
        )
        return None, _finalize_transport_result(result, privacy_context=privacy_context)
    except (ValidationError, TypeError, ValueError) as validation_error:
        if not isinstance(raw_diagram, Mapping) or "base_graph" not in raw_diagram:
            raise

        # Validate the non-graph selection-diagram fields independently. The
        # placeholder exists only to run the existing context-field validators;
        # it is never returned or bound as the source graph in the refusal.
        sanitized = dict(raw_diagram)
        sanitized["base_graph"] = {
            "graph_type": GraphType.DAG.value,
            "nodes": ["__scalar_graph_admission__"],
            "edges": [],
        }
        try:
            diagram = SelectionDiagram.model_validate(sanitized)
        except (ValidationError, TypeError, ValueError):
            raise validation_error from None

        raw_graph = raw_diagram.get("base_graph")
        raw_graph_type = (
            raw_graph.get("graph_type")
            if isinstance(raw_graph, Mapping)
            else getattr(raw_graph, "graph_type", None)
        )
        graph_type_label = (
            raw_graph_type.value if isinstance(raw_graph_type, GraphType) else str(raw_graph_type)
        )
        trace = [
            f"solver_mode:{solver_mode}",
            f"graph_type:{graph_type_label}",
            "graph_profile:causal_graph_profile_invalid",
            "graph_admission_gate:refused:causal_graph_profile_invalid",
        ]
        result = _graph_admission_refusal_result(
            selection_diagram=None,
            treatment=treatment,
            outcome=outcome,
            reason="causal_graph_profile_invalid",
            trace=trace,
            source_context_id=diagram.source_context.context_id,
            target_context_id=diagram.target_context.context_id,
        )
        return None, _finalize_transport_result(result, privacy_context=privacy_context)


class _NoncanonicalSelectionSnapshotError(ValueError):
    """Mark a live input that cannot be copied as its declared IR value."""


def _snapshot_untyped_value(value: Any) -> Any:
    """Copy JSON-like values without invoking custom container or serializer methods."""
    if value is None or type(value) in (str, bool, int, float, bytes):
        return value
    if isinstance(value, Enum):
        return value
    if type(value) in (list, _FrozenList):
        return [_snapshot_untyped_value(item) for item in list.__iter__(value)]
    if type(value) in (dict, _FrozenDict):
        return {
            _snapshot_untyped_value(key): _snapshot_untyped_value(item)
            for key, item in dict.items(value)
        }
    if type(value) is tuple:
        return tuple(_snapshot_untyped_value(item) for item in tuple.__iter__(value))
    if type(value) is frozenset:
        return frozenset(_snapshot_untyped_value(item) for item in value)
    raise _NoncanonicalSelectionSnapshotError(
        f"unsupported untyped IR value: {type(value).__module__}.{type(value).__qualname__}"
    )


def _snapshot_typed_value(value: Any, annotation: Any) -> Any:
    """Copy one typed field through the declared schema, not caller overrides."""
    if annotation is Any:
        return _snapshot_untyped_value(value)

    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Annotated:
        return _snapshot_typed_value(value, args[0])
    if origin is Literal:
        if any(type(value) is type(choice) and value == choice for choice in args):
            return value
        raise _NoncanonicalSelectionSnapshotError("value is outside its declared Literal")
    if origin in (Union, UnionType):
        for candidate in args:
            try:
                return _snapshot_typed_value(value, candidate)
            except _NoncanonicalSelectionSnapshotError:
                continue
        raise _NoncanonicalSelectionSnapshotError("value is outside its declared union")
    if origin is list:
        if type(value) not in (list, _FrozenList):
            raise _NoncanonicalSelectionSnapshotError("noncanonical list field")
        item_type = args[0] if args else Any
        return [_snapshot_typed_value(item, item_type) for item in list.__iter__(value)]
    if origin is tuple:
        if type(value) is not tuple:
            raise _NoncanonicalSelectionSnapshotError("noncanonical tuple field")
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_snapshot_typed_value(item, args[0]) for item in tuple.__iter__(value))
        if len(value) != len(args):
            raise _NoncanonicalSelectionSnapshotError("tuple field arity differs from its schema")
        return tuple(
            _snapshot_typed_value(item, item_type)
            for item, item_type in zip(tuple.__iter__(value), args, strict=True)
        )
    if origin is dict:
        if type(value) not in (dict, _FrozenDict):
            raise _NoncanonicalSelectionSnapshotError("noncanonical mapping field")
        key_type, value_type = args if len(args) == 2 else (Any, Any)
        return {
            _snapshot_typed_value(key, key_type): _snapshot_typed_value(item, value_type)
            for key, item in dict.items(value)
        }
    if origin in (set, frozenset):
        if type(value) not in (set, frozenset):
            raise _NoncanonicalSelectionSnapshotError("noncanonical set field")
        item_type = args[0] if args else Any
        return origin(_snapshot_typed_value(item, item_type) for item in value)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _snapshot_typed_model(value, annotation)
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        if type(value) is not annotation:
            raise _NoncanonicalSelectionSnapshotError("noncanonical enum field")
        return value
    if annotation is type(None):
        if value is not None:
            raise _NoncanonicalSelectionSnapshotError("non-null value for None field")
        return None
    if isinstance(annotation, type) and type(value) is annotation:
        return value
    raise _NoncanonicalSelectionSnapshotError(
        f"unsupported or noncanonical field for {annotation!r}"
    )


def _snapshot_typed_model(instance: Any, model_type: type[Any]) -> Any:
    """Rebuild a model from declared fields without calling instance serializers."""
    if type(instance) is not model_type:
        raise _NoncanonicalSelectionSnapshotError("noncanonical live model class")
    try:
        stored_fields = object.__getattribute__(instance, "__dict__")
    except AttributeError as exc:
        raise _NoncanonicalSelectionSnapshotError("model has no canonical field storage") from exc
    if type(stored_fields) is not dict:
        raise _NoncanonicalSelectionSnapshotError("model field storage is not a plain dictionary")
    if issubclass(model_type, RootModel):
        if set(stored_fields) != {"root"} or "root" not in model_type.model_fields:
            raise _NoncanonicalSelectionSnapshotError("root model storage is not canonical")
        root_field = model_type.model_fields["root"]
        root_value = _snapshot_typed_value(stored_fields["root"], root_field.annotation)
        try:
            return model_type.model_validate(root_value)
        except (TypeError, ValueError, ValidationError) as exc:
            raise _NoncanonicalSelectionSnapshotError(
                "canonical root model reconstruction failed"
            ) from exc

    snapshot: dict[str, Any] = {}
    for field_name, field in model_type.model_fields.items():
        if field_name not in stored_fields:
            raise _NoncanonicalSelectionSnapshotError(f"missing stored model field: {field_name}")
        snapshot[field_name] = _snapshot_typed_value(stored_fields[field_name], field.annotation)
    try:
        return model_type.model_validate(snapshot)
    except (TypeError, ValueError, ValidationError) as exc:
        raise _NoncanonicalSelectionSnapshotError("canonical model reconstruction failed") from exc


def _model_field_snapshot(instance: object, model_type: type[Any]) -> dict[str, Any] | None:
    """Copy canonical Pydantic field storage without invoking instance serializers."""
    if type(instance) is not model_type:
        return None
    try:
        stored_fields = object.__getattribute__(instance, "__dict__")
    except AttributeError:
        return None
    if type(stored_fields) is not dict:
        return None

    snapshot: dict[str, Any] = {}
    for field_name in model_type.model_fields:
        if field_name == "metadata":
            # Metadata is not part of the graph profile consumed by the static owner.
            continue
        if field_name not in stored_fields:
            continue
        value = stored_fields[field_name]
        if isinstance(value, list):
            if type(value) not in (list, _FrozenList):
                return None
            value = list(list.__iter__(value))
        elif isinstance(value, dict):
            if type(value) not in (dict, _FrozenDict):
                return None
            value = dict(dict.items(value))
        snapshot[field_name] = value
    return snapshot


def _canonical_scalar_graph_refusal(
    graph: Any,
) -> tuple[str | None, str, CausalGraphModel | None]:
    """Return the shared canonical snapshot and any scalar transport refusal."""
    from .admg_ops import (
        UnsupportedStaticADMGProfileError,
        _validate_static_admg,
        canonical_causal_graph_snapshot,
        topological_order,
    )

    try:
        canonical_graph = canonical_causal_graph_snapshot(graph)
    except UnsupportedStaticADMGProfileError as exc:
        return exc.limitation_code, exc.graph_type_label, None
    except (AttributeError, TypeError, ValueError):
        return "causal_graph_profile_invalid", "not_established", None

    graph_type_label = canonical_graph.graph_type.value
    if canonical_graph.graph_type in {GraphType.PAG, GraphType.CPDAG}:
        return (
            "partial_graph_completion_semantics_not_established",
            graph_type_label,
            canonical_graph,
        )
    if canonical_graph.graph_type not in {GraphType.DAG, GraphType.ADMG}:
        return "causal_graph_type_not_supported", graph_type_label, canonical_graph

    try:
        # This shared owner returns the exact detached object that downstream
        # transport backends will consume.
        canonical_graph = _validate_static_admg(canonical_graph)
    except UnsupportedStaticADMGProfileError as exc:
        return exc.limitation_code, graph_type_label, canonical_graph
    try:
        topological_order(canonical_graph)
    except (AttributeError, TypeError, ValueError):
        return "causal_graph_profile_invalid", graph_type_label, canonical_graph
    return None, graph_type_label, canonical_graph


def scalar_graph_admission_refusal(
    *,
    selection_diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    solver_mode: str,
    pag_identification_policy: PAGIdentificationPolicy | str | None,
    policy_present: bool | None = None,
    privacy_context: TransportPrivacyContext | None = None,
) -> TransportabilityResult | None:
    """Refuse scalar claims unless the complete canonical graph profile is admitted.

    ``policy_present`` preserves the distinction between an absent optional value
    and a supplied null at mapping-based Foundry boundaries. Direct solver calls
    retain their existing optional-``None`` contract by inferring presence from a
    non-null value.
    """
    if type(selection_diagram) is not SelectionDiagram:
        reason, graph_type_label = (
            "causal_graph_profile_invalid",
            "noncanonical_selection_diagram_object",
        )
        refusal_diagram: SelectionDiagram | None = None
    else:
        diagram_fields = object.__getattribute__(selection_diagram, "__dict__")
        graph = diagram_fields.get("base_graph")
        reason, graph_type_label, _canonical_graph = _canonical_scalar_graph_refusal(graph)
        refusal_diagram = selection_diagram
    if reason is None:
        return None

    supplied = pag_identification_policy is not None if policy_present is None else policy_present
    invalid_policy = (
        reason == "partial_graph_completion_semantics_not_established"
        and supplied
        and (
            pag_identification_policy is None or not _is_valid_pag_policy(pag_identification_policy)
        )
    )
    if invalid_policy:
        reason = "pag_identification_policy_invalid"

    trace = [
        f"solver_mode:{solver_mode}",
        f"graph_type:{graph_type_label}",
        f"graph_profile:{reason}",
    ]
    if reason == "partial_graph_completion_semantics_not_established":
        if not supplied:
            trace.append("pag_policy_input:absent")
        else:
            effective_policy = (
                pag_identification_policy.value
                if isinstance(pag_identification_policy, PAGIdentificationPolicy)
                else pag_identification_policy
            )
            trace.append(f"pag_policy_effective:{effective_policy};origin:not_established")
    elif reason == "pag_identification_policy_invalid":
        trace.append("pag_policy_input:invalid_present_value")
    trace.append(f"graph_admission_gate:refused:{reason}")

    result = _graph_admission_refusal_result(
        selection_diagram=refusal_diagram,
        treatment=treatment,
        outcome=outcome,
        reason=reason,
        trace=trace,
    )
    return _finalize_transport_result(result, privacy_context=privacy_context)


def scalar_graph_refusal_proof_bundle(
    result: TransportabilityResult,
) -> ProofBundle | None:
    """Build the non-adjudicative proof projection for a graph-admission refusal."""
    if result.unsupported_reason not in _NON_ADJUDICATIVE_TRANSPORT_REFUSALS:
        return None
    return ProofBundle(
        proof_status="oracle_needed",
        proof_stratum="A1_extended",
        theorem_family=str(result.algorithm_version or "transportability"),
        completeness_regime="sound_incomplete",
        implementation_coverage="scalar_graph_admission_gate",
        query_ref=str(result.query or ""),
        proof_trace=list(result.identification_trace),
        assumptions=[],
        metadata={
            "status": result.status.value,
            "transport_mode": result.transport_mode.value,
            "reason": result.unsupported_reason,
        },
    )


def _should_use_probabilistic_pag_path(
    *,
    selection_diagram: SelectionDiagram,
    pag_identification_policy: PAGIdentificationPolicy | str | None,
) -> bool:
    graph_type = getattr(selection_diagram.base_graph.graph_type, "value", "")
    if graph_type != "pag":
        return False
    if pag_identification_policy is None:
        return True
    try:
        return (
            PAGIdentificationPolicy(str(pag_identification_policy))
            is PAGIdentificationPolicy.PROBABILISTIC
        )
    except Exception:
        return True


def _attach_estimand_ast(
    result: TransportabilityResult,
    estimand_ast: Any,
) -> TransportabilityResult:
    """Return a copy of *result* with *estimand_ast* serialised into the result."""
    return result.model_copy(update={"estimand_ast": estimand_ast.model_dump(mode="json")})


def _estimand_ast_to_transport_formula(
    ast: Any,
    *,
    engine: str,
) -> TransportFormula | None:
    """Convert a symbolic EstimandAST to a TransportFormula for the result contract.

    Extracts stratification variables, source quantities, and target quantities
    from the tree structure of the estimand.

    Returns None when the AST shape is not expressible as a simple TransportFormula.
    """
    from polisyos.ir.analytics.estimand import DistributionDomain

    try:
        latex = ast.to_latex()
        dist_refs = ast.collect_distribution_refs()

        source_qtys = [
            ref.to_latex()
            for ref in dist_refs
            if ref.domain in {DistributionDomain.SOURCE, DistributionDomain.EXPERIMENTAL}
        ]
        target_qtys = [
            ref.to_latex() for ref in dist_refs if ref.domain is DistributionDomain.TARGET
        ]

        # Extract summation/stratification variables from SumNode root or first SumNode child
        strat_vars: list[str] = []
        root = ast.root
        if hasattr(root, "summation_vars"):
            strat_vars = list(root.summation_vars)
        elif hasattr(root, "factors"):
            for factor in root.factors:
                if hasattr(factor, "summation_vars"):
                    strat_vars = list(factor.summation_vars)
                    break

        adj_type = "transport_formula"
        if not strat_vars:
            adj_type = "direct"

        return TransportFormula(
            formula_str=latex,
            stratification_variables=strat_vars,
            stratification_details=[],
            source_quantities=source_qtys,
            target_quantities=target_qtys,
            adjustment_type=adj_type,
        )
    except Exception:
        return None


def _try_tr_via_id_engine(
    *,
    diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    backend_id: CausalBackendId,
    trace: list[str],
) -> TransportabilityResult | None:
    """Attempt identification via the formal TR algorithm from id_engine.

    Runs :func:`tr_algorithm` on the selection diagram, applies the do-calculus
    simplification post-pass via :func:`rewrite_estimand`, converts the resulting
    :class:`EstimandAST` to a :class:`TransportFormula`, and returns a
    :class:`TransportabilityResult`.

    Returns None if identification fails or the estimand cannot be converted.
    """
    try:
        from polisyos.foundry.methods.catalog.causal.do_calculus import (
            rewrite_estimand,
        )
        from polisyos.foundry.methods.catalog.causal.id_engine import (
            IdentificationStatus,
            tr_algorithm,
        )
    except ImportError:
        return None

    try:
        id_result = tr_algorithm(
            treatment=frozenset({treatment}),
            outcome=frozenset({outcome}),
            selection_diagram=diagram,
        )
    except Exception:
        return None

    if id_result.status is not IdentificationStatus.IDENTIFIED:
        return None
    if id_result.estimand_ast is None:
        return None

    # Apply do-calculus simplification post-pass
    try:
        simplified_ast, rewrite_steps = rewrite_estimand(id_result.estimand_ast, diagram.base_graph)
    except Exception:
        simplified_ast = id_result.estimand_ast
        rewrite_steps = []

    # Convert EstimandAST to TransportFormula
    formula = _estimand_ast_to_transport_formula(simplified_ast, engine=backend_id.value)
    if formula is None:
        return None

    engine_tag = f"id_engine_tr:{backend_id.value}"
    n_rewrite = len(rewrite_steps)
    extra_trace = [
        *trace,
        f"symbolic_backend_selected:{backend_id.value}",
        "tr_id_engine_identified",
    ]
    if n_rewrite > 0:
        extra_trace.append(f"do_calculus_rewrite:{n_rewrite}_steps")

    context_penalty = min(float(diagram.context_distance) * 0.35, 0.6)
    data_penalty = min(0.6, 0.15 * len(formula.target_quantities))

    base_result = TransportabilityResult(
        query=f"P*({outcome}|do({treatment}))",
        status=TransportabilityStatus.IDENTIFIED,
        transport_mode=(
            TransportMode.TRANSPORT_FORMULA if formula.target_quantities else TransportMode.DIRECT
        ),
        transport_formula=formula if formula.target_quantities else None,
        base_confidence=1.0,
        context_distance_penalty=context_penalty,
        data_availability_penalty=data_penalty,
        final_confidence=max(0.0, 1.0 - context_penalty - data_penalty),
        algorithm_version="trso_v2",
        identification_engine=engine_tag,
        identification_trace=extra_trace,
        required_target_data=list(formula.target_quantities),
        source_context_id=diagram.source_context.context_id,
        target_context_id=diagram.target_context.context_id,
    )

    return _attach_estimand_ast(base_result, simplified_ast)


def _s_admissibility_refusal(
    *,
    diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    reason: str,
    trace: list[str],
    s_admissibility: str,
) -> TransportabilityResult:
    """Return an explicit limitation when the source-law route cannot be proved."""
    graph = diagram.base_graph
    return TransportabilityResult(
        query=f"P*({outcome}|do({treatment}))",
        status=TransportabilityStatus.UNSUPPORTED,
        transport_mode=TransportMode.NONE,
        base_confidence=0.0,
        context_distance_penalty=0.0,
        data_availability_penalty=0.0,
        final_confidence=0.0,
        algorithm_version="s_admissibility_source_id_v1",
        identification_engine="id_engine_s_admissibility",
        identification_trace=[*trace, f"s_admissibility:refused:{reason}"],
        unsupported_reason=reason,
        feasible=False,
        required_target_data=[],
        source_context_id=diagram.source_context.context_id,
        target_context_id=diagram.target_context.context_id,
        source_graph_type=graph.graph_type,
        source_graph_sha256=graph_content_sha256(graph),
        metadata={
            "gate_predicates": {
                "s_admissibility": s_admissibility,
                "source_effect_identification": "not_established",
            },
            "selection_targets": sorted({node.target_variable for node in diagram.s_nodes}),
        },
    )


def _s_admissibility_source_law_result(
    *,
    diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    trace: list[str],
) -> TransportabilityResult | None:
    """Use do-graph m-separation and native ID for a zero-adjustment source law.

    A source population-selection variable is irrelevant to the transported
    effect when it is m-separated from the outcome after the actual treatment
    intervention. Both graph surgery and m-separation preserve directed and
    bidirected endpoint semantics. None means this sufficient condition did not
    hold; it is not evidence that the effect is unidentifiable.
    """
    from polisyos.foundry.methods.catalog.causal.admg_ops import (
        augment_with_s_nodes,
        do_operator,
        m_separation,
    )
    from polisyos.foundry.methods.catalog.causal.id_engine.core import (
        IdentificationStatus,
        ancestors,
        id_algorithm,
    )
    from polisyos.ir.analytics.estimand import DistributionDomain, EstimandAST

    graph = diagram.base_graph
    if not diagram.s_nodes or graph.graph_type not in {GraphType.DAG, GraphType.ADMG}:
        return None

    selection_targets = frozenset(node.target_variable for node in diagram.s_nodes)
    synthetic_names = frozenset(f"S_{name}" for name in selection_targets)
    if synthetic_names & set(graph.nodes):
        return _s_admissibility_refusal(
            diagram=diagram,
            treatment=treatment,
            outcome=outcome,
            reason="s_admissibility_selection_node_identity_collision",
            trace=trace,
            s_admissibility="not_established",
        )

    try:
        augmented_graph = augment_with_s_nodes(graph, selection_targets)
        mutilated_graph = do_operator(
            augmented_graph,
            frozenset({treatment}),
        )
        separated = m_separation(
            mutilated_graph,
            synthetic_names,
            frozenset({outcome}),
            frozenset(),
        )
    except Exception as exc:
        return _s_admissibility_refusal(
            diagram=diagram,
            treatment=treatment,
            outcome=outcome,
            reason=f"s_admissibility_graph_operation_unavailable:{type(exc).__name__}",
            trace=trace,
            s_admissibility="not_established",
        )

    if not separated:
        return None

    try:
        identification = id_algorithm(
            treatment=frozenset({treatment}),
            outcome=frozenset({outcome}),
            graph=graph,
            domain=DistributionDomain.SOURCE,
        )
    except Exception as exc:
        return _s_admissibility_refusal(
            diagram=diagram,
            treatment=treatment,
            outcome=outcome,
            reason=f"s_admissible_source_id_unavailable:{type(exc).__name__}",
            trace=[
                *trace,
                "s_admissibility:recomputed_true",
                "source_effect_identification:not_established",
            ],
            s_admissibility="recomputed_true",
        )

    ast = identification.estimand_ast
    # Native ID represents a query treatment removed by ancestral reduction as
    # the empty set ("[]") in its AST container; accept that marginal law only
    # when the treatment is not an ancestor of the outcome in the admitted graph.
    treatment_is_outcome_ancestor = treatment in ancestors(
        graph,
        frozenset({outcome}),
    )
    ast_treatment_matches = type(ast) is EstimandAST and (
        ast.treatment == treatment or (not treatment_is_outcome_ancestor and ast.treatment == "[]")
    )
    if (
        identification.status is not IdentificationStatus.IDENTIFIED
        or type(ast) is not EstimandAST
        or not ast_treatment_matches
        or ast.outcome != outcome
    ):
        status = getattr(identification.status, "value", "not_established")
        return _s_admissibility_refusal(
            diagram=diagram,
            treatment=treatment,
            outcome=outcome,
            reason=f"s_admissible_source_effect_not_identified:{status}",
            trace=[
                *trace,
                "s_admissibility:recomputed_true",
                *getattr(identification, "trace", []),
            ],
            s_admissibility="recomputed_true",
        )

    distribution_refs = ast.collect_distribution_refs()
    if not distribution_refs or any(
        ref.domain is not DistributionDomain.SOURCE for ref in distribution_refs
    ):
        return _s_admissibility_refusal(
            diagram=diagram,
            treatment=treatment,
            outcome=outcome,
            reason="s_admissibility_source_estimand_not_source_law",
            trace=[
                *trace,
                "s_admissibility:recomputed_true",
                "source_effect_identification:identified_ast_domain_invalid",
            ],
            s_admissibility="recomputed_true",
        )

    source_quantities = [ref.to_latex().replace("P(", "P_s(", 1) for ref in distribution_refs]
    source_law = ast.to_latex().replace("P(", "P_s(")
    formula = TransportFormula(
        formula_str=f"P^*({outcome}|do({treatment})) = {source_law}",
        source_quantities=source_quantities,
        target_quantities=[],
        adjustment_type="s_admissibility_source_law",
    )
    graph_sha256 = graph_content_sha256(graph)
    return TransportabilityResult(
        query=f"P*({outcome}|do({treatment}))",
        status=TransportabilityStatus.IDENTIFIED,
        transport_mode=TransportMode.TRANSPORT_FORMULA,
        transport_formula=formula,
        base_confidence=1.0,
        context_distance_penalty=0.0,
        data_availability_penalty=0.0,
        final_confidence=1.0,
        algorithm_version="s_admissibility_source_id_v1",
        identification_engine="id_engine_s_admissibility",
        identification_trace=[
            *trace,
            "s_admissibility:recomputed_true_by_do_graph_m_separation",
            *identification.trace,
        ],
        required_target_data=[],
        source_context_id=diagram.source_context.context_id,
        target_context_id=diagram.target_context.context_id,
        source_graph_type=graph.graph_type,
        source_graph_sha256=graph_sha256,
        estimand_ast=ast.model_dump(mode="json"),
        metadata={
            "gate_predicates": {
                "s_admissibility": "recomputed",
                "source_effect_identification": "recomputed",
            },
            "s_admissibility_graph_sha256": graph_sha256,
            "s_admissibility_selection_targets": sorted(selection_targets),
            "source_effect_identification_status": identification.status.value,
        },
    )


def _run_symbolic_backend(
    *,
    backend_id: CausalBackendId,
    diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    trace: list[str],
    surrogate_data_profile: object = Y0_SURROGATE_DATA_PROFILE_ABSENT,
) -> TransportabilityResult | None:
    base_trace = [*trace, f"symbolic_backend_selected:{backend_id.value}"]
    from .symbolic_identify import (
        _run_y0_trso,
        _unsupported_symbolic_result,
        _y0_direct_result,
    )

    if backend_id is CausalBackendId.Y0 and not diagram.s_nodes:
        result, _proof = _y0_direct_result(
            diagram=diagram,
            treatment=treatment,
            outcome=outcome,
            trace=base_trace + ["family:direct", "operation:y0.identify_outcomes"],
        )
        return result
    if backend_id is CausalBackendId.Y0:
        result, _proof = _run_y0_trso(
            diagram=diagram,
            treatment=treatment,
            outcome=outcome,
            raw_profile=surrogate_data_profile,
            trace=base_trace + ["family:trso", "operation:y0.identify_target_outcomes"],
        )
        return result

    return _unsupported_symbolic_result(
        diagram=diagram,
        treatment=treatment,
        outcome=outcome,
        trace=base_trace,
        backend_name=backend_id.value,
        reason=f"backend_execution_adapter_not_implemented:{backend_id.value}",
        metadata={
            "backend_requested": backend_id.value,
            "backend_call_attempted": False,
            "backend_call_established": False,
            "gate_predicates": {"backend_operation_result": "not_established"},
        },
    )


def _target_population_profile_refusal(
    *,
    diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    trace: list[str],
    reason: str,
) -> TransportabilityResult:
    """Refuse an invalid or incorrectly bound joint-population profile."""
    return TransportabilityResult(
        query=f"P*({outcome}|do({treatment}))",
        status=TransportabilityStatus.UNSUPPORTED,
        transport_mode=TransportMode.NONE,
        base_confidence=0.0,
        context_distance_penalty=0.0,
        data_availability_penalty=0.0,
        final_confidence=0.0,
        algorithm_version="trso_v2_target_population_profile",
        identification_engine="bounds_only",
        identification_trace=trace,
        unsupported_reason=reason,
        warnings=["The target population profile did not bind to this query, graph, or contexts."],
        source_context_id=diagram.source_context.context_id,
        target_context_id=diagram.target_context.context_id,
        source_graph_type=diagram.base_graph.graph_type,
        source_graph_sha256=graph_content_sha256(diagram.base_graph),
        metadata={
            "gate_predicates": {"target_population_profile": "not_established"},
        },
    )


def _run_bounds_only(
    *,
    diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    trace: list[str],
    target_population_profile: TargetPopulationTransportProfile | None = None,
) -> TransportabilityResult:
    try:
        partial = transport_bounds(
            selection_diagram=diagram,
            target_population_profile=target_population_profile,
        )
    except Exception as exc:
        return TransportabilityResult(
            query=f"P*({outcome}|do({treatment}))",
            status=TransportabilityStatus.UNSUPPORTED,
            transport_mode=TransportMode.NONE,
            base_confidence=0.0,
            context_distance_penalty=0.0,
            data_availability_penalty=0.0,
            final_confidence=0.0,
            algorithm_version="trso_v2_bounds",
            identification_engine="bounds_only",
            identification_trace=[*trace, "transport_bounds:call_failed"],
            unsupported_reason=f"transport_bounds_api_error:{type(exc).__name__}",
            warnings=["The transport-bounds operation failed; no bound was established."],
            metadata={
                "backend_call_attempted": True,
                "backend_call_established": False,
                "backend_error_type": type(exc).__name__,
                "gate_predicates": {"backend_operation_result": "not_established"},
            },
            source_context_id=diagram.source_context.context_id,
            target_context_id=diagram.target_context.context_id,
        )
    profile_bounds = (
        partial.solver_metadata.get("target_population_transport")
        if target_population_profile is not None
        else None
    )
    warnings = [
        "Exact transport identification unavailable; emitted transport-aware bounds fallback."
    ]
    if target_population_profile is not None and profile_bounds is not None:
        coverage = profile_bounds["transport_rule_coverage_interval"]
        warnings = [
            (
                "Source-to-target transport rules cover "
                f"{float(coverage[0]):.0%}–{float(coverage[1]):.0%} of target mass; subgroup "
                "effects and independent target evidence remain available in the machine-readable result."
            ),
            "The aggregate bound includes unsupported or missing joint-cell mass; "
            "caller-asserted source effect and transfer evidence remain unverified.",
        ]
    return TransportabilityResult(
        query=f"P*({outcome}|do({treatment}))",
        status=TransportabilityStatus.BOUNDED_NON_IDENTIFIED,
        transport_mode=TransportMode.BOUNDS_ONLY,
        base_confidence=0.35,
        context_distance_penalty=min(float(diagram.context_distance) * 0.3, 0.5),
        data_availability_penalty=0.35,
        final_confidence=max(0.0, 0.35 - min(float(diagram.context_distance) * 0.1, 0.2)),
        algorithm_version="trso_v2_bounds",
        identification_engine="bounds_only",
        identification_trace=[
            *trace,
            (
                "family:target_population_transport_bounds"
                if target_population_profile is not None
                else "family:transport_bounds"
            ),
        ],
        warnings=warnings,
        partial_identification_result=partial,
        required_target_data=sorted({node.target_variable for node in diagram.s_nodes}),
        source_context_id=diagram.source_context.context_id,
        target_context_id=diagram.target_context.context_id,
        metadata=(
            {
                "target_population_transport_profile_sha256": profile_bounds["profile_sha256"],
                "transport_rule_coverage_interval": profile_bounds[
                    "transport_rule_coverage_interval"
                ],
                "gate_predicates": {
                    "target_population_profile": "consumer_asserted",
                    "effect_and_transfer_evidence": "not_established",
                },
            }
            if target_population_profile is not None
            else {}
        ),
    )


def _run_simplified_legacy(
    *,
    diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    trace: list[str],
    pag_identification_policy: PAGIdentificationPolicy | str | None,
    pag_max_dag_samples: int,
    pag_threshold: float,
    pag_seed: int,
) -> TransportabilityResult | None:
    from polisyos.foundry.methods.catalog.causal.transport_check import (
        _legacy_pure_step,
    )

    payload = _legacy_pure_step(
        {
            "selection_diagram": diagram.model_dump(mode="json"),
            "query_treatment": treatment,
            "query_outcome": outcome,
        },
        {
            "pag_identification_policy": pag_identification_policy,
            "pag_max_dag_samples": pag_max_dag_samples,
            "pag_threshold": pag_threshold,
            "pag_seed": pag_seed,
        },
    )
    legacy = TransportabilityResult.model_validate(payload["transport_result"])
    next_trace = [*trace, "legacy_simplified_fallback"]
    return legacy.model_copy(
        update={
            "algorithm_version": (
                "trso_v2"
                if legacy.algorithm_version == "simplified_tr_v2"
                else legacy.algorithm_version
            ),
            "identification_engine": "simplified_legacy",
            "identification_trace": [*legacy.identification_trace, *next_trace],
        }
    )


def _direct_result(
    *,
    diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    engine: str,
    trace: list[str],
) -> TransportabilityResult:
    lagged_count = _lagged_edge_count(diagram.base_graph)
    return TransportabilityResult(
        query=f"P*({outcome}|do({treatment}))",
        status=TransportabilityStatus.IDENTIFIED,
        transport_mode=TransportMode.DIRECT,
        base_confidence=1.0,
        context_distance_penalty=0.0,
        data_availability_penalty=0.0,
        final_confidence=1.0,
        algorithm_version="trso_v2",
        identification_engine=engine,
        identification_trace=trace,
        source_context_id=diagram.source_context.context_id,
        target_context_id=diagram.target_context.context_id,
        assumes_time_stationarity=lagged_count > 0,
        lagged_edge_count=lagged_count,
        temporal_distance_penalty=min(0.3, float(diagram.context_distance) * 0.2)
        if lagged_count > 0
        else 0.0,
    )


def _identified_formula_result(
    *,
    diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    engine: str,
    formula: TransportFormula,
    trace: list[str],
) -> TransportabilityResult:
    context_penalty = min(float(diagram.context_distance) * 0.35, 0.6)
    data_penalty = min(0.6, 0.15 * len(formula.target_quantities))
    return TransportabilityResult(
        query=f"P*({outcome}|do({treatment}))",
        status=TransportabilityStatus.IDENTIFIED,
        transport_mode=TransportMode.TRANSPORT_FORMULA,
        transport_formula=formula,
        base_confidence=1.0,
        context_distance_penalty=context_penalty,
        data_availability_penalty=data_penalty,
        final_confidence=max(0.0, 1.0 - context_penalty - data_penalty),
        algorithm_version="trso_v2",
        identification_engine=engine,
        identification_trace=trace,
        required_target_data=list(formula.target_quantities),
        source_context_id=diagram.source_context.context_id,
        target_context_id=diagram.target_context.context_id,
    )


def _partial_formula_result(
    *,
    diagram: SelectionDiagram,
    treatment: str,
    outcome: str,
    engine: str,
    formula: TransportFormula,
    identified_region: dict[str, Any],
    trace: list[str],
) -> TransportabilityResult:
    context_penalty = min(float(diagram.context_distance) * 0.35, 0.7)
    data_penalty = min(0.7, 0.2 * len(formula.target_quantities))
    return TransportabilityResult(
        query=f"P*({outcome}|do({treatment}))",
        status=TransportabilityStatus.PARTIALLY_IDENTIFIED,
        transport_mode=TransportMode.TRANSPORT_FORMULA,
        transport_formula=formula,
        identified_region=identified_region,
        base_confidence=0.7,
        context_distance_penalty=context_penalty,
        data_availability_penalty=data_penalty,
        final_confidence=max(0.0, 0.7 - context_penalty - data_penalty),
        algorithm_version="trso_v2",
        identification_engine=engine,
        identification_trace=trace,
        required_target_data=list(formula.target_quantities),
        source_context_id=diagram.source_context.context_id,
        target_context_id=diagram.target_context.context_id,
        warnings=["Transportability only partially identified for this graph shape."],
    )


def _frontdoor_formula(*, treatment: str, outcome: str, mediator: str) -> TransportFormula:
    normalized = normalize_transport_formula(
        formula=(
            f"P*({outcome}|do({treatment})) = "
            f"Σ_{{{mediator}}} P*({mediator}|{treatment}) * "
            f"Σ_{{{treatment}}} P({outcome}|{mediator},{treatment})P({treatment})"
        )
    )
    return TransportFormula(
        formula_str=normalized.formula_str,
        stratification_variables=[*normalized.stratification_variables] or [mediator],
        stratification_details=[
            StratificationVariable(
                name=mediator,
                role=SNodeRole.MEDIATOR,
                requires_conditional=True,
                condition_on_treatment=treatment,
            )
        ],
        source_quantities=[*normalized.source_quantities]
        or [f"P({outcome}|{mediator},{treatment})", f"P({treatment})"],
        target_quantities=[*normalized.target_quantities] or [f"P*({mediator}|{treatment})"],
        adjustment_type="frontdoor_symbolic",
    )


def _rule2_formula(
    *,
    treatment: str,
    outcome: str,
    adjustment_vars: list[str],
) -> TransportFormula:
    adjustment = ",".join(adjustment_vars)
    normalized = normalize_transport_formula(
        formula=(
            f"P*({outcome}|do({treatment})) = "
            f"Σ_{{{adjustment}}} P({outcome}|do({treatment}),{adjustment})P*({adjustment})"
        )
    )
    return TransportFormula(
        formula_str=normalized.formula_str,
        stratification_variables=list(adjustment_vars),
        stratification_details=[
            StratificationVariable(
                name=var,
                role=SNodeRole.PRE_TREATMENT_COVARIATE,
                requires_conditional=False,
            )
            for var in adjustment_vars
        ],
        source_quantities=[*normalized.source_quantities]
        or [f"P({outcome}|do({treatment}),{adjustment})"],
        target_quantities=[*normalized.target_quantities] or [f"P*({adjustment})"],
        adjustment_type="do_calculus_rule2",
    )


def _rule3_formula(
    *,
    treatment: str,
    outcome: str,
    s_nodes: Iterable[Any],
) -> TransportFormula:
    instruments = [
        str(item.target_variable) for item in s_nodes if item.role is SNodeRole.INSTRUMENT
    ]
    instrument = instruments[0] if instruments else "z"
    normalized = normalize_transport_formula(
        formula=(
            f"P*({outcome}|do({treatment})) partially identified via "
            f"Σ_{{{instrument}}} P({outcome}|{instrument},do({treatment}))P*({instrument})"
        )
    )
    return TransportFormula(
        formula_str=normalized.formula_str,
        stratification_variables=[instrument],
        stratification_details=[
            StratificationVariable(
                name=instrument,
                role=SNodeRole.INSTRUMENT,
                requires_conditional=False,
            )
        ],
        source_quantities=[*normalized.source_quantities]
        or [f"P({outcome}|{instrument},do({treatment}))"],
        target_quantities=[*normalized.target_quantities] or [f"P*({instrument})"],
        adjustment_type="do_calculus_rule3_partial",
    )


def _c_component_formula(
    *,
    treatment: str,
    outcome: str,
    component_vars: list[str],
) -> TransportFormula:
    adjustment = ",".join(component_vars)
    normalized = normalize_transport_formula(
        formula=(
            f"P*({outcome}|do({treatment})) partially identified via "
            f"Π_{{c in {adjustment}}} P*({{c}}) * P({outcome}|do({treatment}),{adjustment})"
        )
    )
    return TransportFormula(
        formula_str=normalized.formula_str,
        stratification_variables=list(component_vars),
        stratification_details=[
            StratificationVariable(
                name=var,
                role=SNodeRole.MEDIATOR,
                requires_conditional=False,
            )
            for var in component_vars
        ],
        source_quantities=[*normalized.source_quantities]
        or [f"P({outcome}|do({treatment}),{adjustment})"],
        target_quantities=[*normalized.target_quantities] or [f"P*({adjustment})"],
        adjustment_type="c_component_factorization_partial",
    )


def _frontdoor_mediator(
    *,
    graph_nodes: list[str],
    directed_edges: set[tuple[str, str]],
    treatment: str,
    outcome: str,
) -> str | None:
    del graph_nodes
    mediators = sorted(
        {
            mediator
            for src, mediator in directed_edges
            if src == treatment and (mediator, outcome) in directed_edges
        }
    )
    return mediators[0] if mediators else None


def _rule2_adjustment_candidates(
    *,
    graph_nodes: list[str],
    s_node_roles: dict[str, Any],
    treatment: str,
    outcome: str,
) -> list[str]:
    preferred = [
        node
        for node in graph_nodes
        if node != treatment and s_node_roles.get(node) is SNodeRole.PRE_TREATMENT_COVARIATE
    ]
    if preferred:
        return sorted(preferred)
    heuristics = [node for node in graph_nodes if node not in {treatment, outcome}]
    return sorted(heuristics[:1])


def _c_component_candidates(s_nodes: list[Any]) -> list[str]:
    components = sorted(
        {str(node.target_variable) for node in s_nodes if node.role is SNodeRole.MEDIATOR}
    )
    if len(components) >= 2:
        return components
    return []


def _directed_edges(graph: Any) -> set[tuple[str, str]]:
    directed: set[tuple[str, str]] = set()
    for edge in graph.edges:
        if not isinstance(edge, CausalEdge):
            continue
        if edge.mark_src is EdgeMark.ARROW and edge.mark_dst in {
            EdgeMark.TAIL,
            EdgeMark.CIRCLE,
        }:
            directed.add((edge.dst, edge.src))
            continue
        if edge.mark_dst is EdgeMark.ARROW and edge.mark_src in {
            EdgeMark.TAIL,
            EdgeMark.CIRCLE,
        }:
            directed.add((edge.src, edge.dst))
            continue
        if edge.mark_src is EdgeMark.TAIL and edge.mark_dst is EdgeMark.TAIL:
            continue
        directed.add((edge.src, edge.dst))
    return directed


def _lagged_edge_count(graph: Any) -> int:
    return sum(
        1 for edge in getattr(graph, "edges", []) if getattr(edge, "lag", None) not in (None, 0)
    )


def _backend_order(mode: str, *, allow_degraded_transport: bool) -> list[CausalBackendId]:
    if mode == "simplified":
        return [CausalBackendId.SIMPLIFIED_LEGACY]
    if mode == "symbolic_y0":
        base = [CausalBackendId.Y0, CausalBackendId.BOUNDS_ONLY]
    elif mode == "symbolic_r":
        base = [CausalBackendId.R_CAUSALEFFECT, CausalBackendId.BOUNDS_ONLY]
    else:
        base = [
            CausalBackendId.Y0,
            CausalBackendId.R_CAUSALEFFECT,
            CausalBackendId.BOUNDS_ONLY,
        ]
    if allow_degraded_transport and CausalBackendId.SIMPLIFIED_LEGACY not in base:
        base.append(CausalBackendId.SIMPLIFIED_LEGACY)
    return base


def _normalize_solver_mode(raw: str | None) -> str:
    token = str(raw or "auto").strip().lower()
    if token not in _VALID_SOLVER_MODES:
        return "auto"
    if token == "symbolic":
        return "full_auto"
    return token


__all__ = [
    "TransportCandidateMemberBindingError",
    "evaluate_pag_member_candidate",
    "solve_transportability",
]
