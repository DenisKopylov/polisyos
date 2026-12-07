"""Review a selected native Core rehearsal without granting campaign authority."""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts.canonical_profile import read_core_json_artifact
from polisyos.core.artifacts.manifest import ArtifactRef, artifact_ref_identity_key
from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
from polisyos.runtime.quality.source_truth import DEFAULT_SOURCE_TRUTH_LATTICE_PATH
from polisyos.runtime.quality.workspace.scientist_node_adapters import (
    SCIENTIST_NODE_ADAPTER_RULE_VERSION,
    AdapterConformanceResult,
    recompute_adapter_candidate_preservation,
    verify_adapter_artifact_binding,
)
from polisyos.runtime.quality.workspace.workflow_playbook_projection import (
    CandidatePlaybookStep,
    build_workflow_playbook_registry,
)
from polisyos.scientist.nodes.builtins.state_keys import ARTIFACT_POLICY_REQUEST_FRAME_REF
from polisyos.scientist.validation.policy_verified.models import PolicyRequestFrame

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactStore
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.runtime.http.services.adapters.core_run import TerminalCoreRunSource
    from polisyos.runtime.http.services.cycle_board_health import DemandReadingId
    from polisyos.runtime.quality.grounding_effort import GroundingEffortReading

_LOCAL_DIRECTORY = "cycle-board-local-history"
_MAXIMUM_SELECTION_BYTES = 16_384
_MAXIMUM_OWNER_BYTES = 1_000_000
_MAXIMUM_GROUNDING_ATTEMPT_BYTES = 2_000_000
_DIGEST_PATTERN = r"^sha256:[a-f0-9]{64}$"
_G4_INPUT = "quality.g4.promotion_input_set"
_G4_OUTPUT = "quality.g4.promotion_records"
_G6_INPUT = "quality.g6.request_envelope"
_G6_OUTPUT = "quality.g6.agent_run_records"
_ADAPTER_ROSTER = "quality.adapter.attempt_roster"
_ADAPTER_OBLIGATION = "quality.adapter_conformance_obligation"
_ADAPTER_REPORT = "gy.adapter_conformance"
_POLICY_REQUEST_WORKFLOW = "scientist_policy_verified"
_GROUNDING_ROSTER = "quality.t1.grounding_roster"
_GROUNDING_CENSUS = "quality.t1.grounding_census"
_GROUNDING_EFFORT = "quality.t1.grounding_effort"
_OWNER_COMPONENTS = {
    _G4_INPUT: "g4",
    _G4_OUTPUT: "g4",
    _G6_INPUT: "g6",
    _G6_OUTPUT: "g6",
    _GROUNDING_ROSTER: "grounding_effort",
    _GROUNDING_CENSUS: "grounding_effort",
    _GROUNDING_EFFORT: "grounding_effort",
}


class _RunSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["policyos.cycle_board.local_history.v2"]
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    reviewer_issuer: str = Field(min_length=1)
    reviewer_sub: str = Field(min_length=1)
    run_id: str = Field(min_length=1, max_length=180)
    source_commit: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
    terminal_ref: ArtifactRef


class _AdapterRoster(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    invocation_ids: tuple[str]
    workflow_id: str
    declared_candidate: CandidatePlaybookStep
    selected_path: Literal["runtime_to_cas"]
    selected_applicable_families: tuple[Literal["runtime_refs"]]
    lattice_sha256: Annotated[str, Field(pattern=_DIGEST_PATTERN)]
    native_input: ArtifactRef
    run_scope: str = Field(min_length=1)


class _AdapterObligation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    invocation_id: str
    adapter_id: str
    adapter_path: Literal["runtime_to_cas"]
    field_family: Literal["runtime_refs"]
    expected_output_keys: tuple[str, ...] = Field(min_length=1)


@dataclass(frozen=True)
class CycleBoardLocalObservation:
    """A protected native rehearsal reading and the source scope of its observations."""

    window_start: str | None = None
    window_end: str | None = None
    adapter_counts: tuple[int, int] | None = None
    promotion_counts: tuple[int, int] | None = None
    demand_counts: dict[DemandReadingId, tuple[int, int]] = field(default_factory=dict)
    source_refs: tuple[str, ...] = ()
    grounding_effort: GroundingEffortReading | None = None
    grounding_source_refs: tuple[str, ...] = ()


def _select_run(
    root: Path, digest: str, scope: AccessScope, issuer: str | None
) -> _RunSelection | None:
    if not issuer or not re.fullmatch(_DIGEST_PATTERN, digest):
        return None
    source_root = (root / _LOCAL_DIRECTORY).resolve()
    path = (source_root / f"{digest.removeprefix('sha256:')}.json").resolve()
    if not source_root.is_relative_to(root.resolve()) or not path.is_relative_to(source_root):
        return None
    try:
        if not path.is_file():
            return None
        with path.open("rb") as handle:
            raw = handle.read(_MAXIMUM_SELECTION_BYTES + 1)
        if len(raw) > _MAXIMUM_SELECTION_BYTES or f"sha256:{sha256(raw).hexdigest()}" != digest:
            return None
        selection = _RunSelection.model_validate_json(raw)
    except (OSError, ValueError):
        return None
    if (
        scope.principal_type != "user"
        or selection.tenant_id != scope.tenant_id
        or selection.cell_id != scope.cell_id
        or selection.reviewer_issuer != issuer
        or selection.reviewer_sub != scope.user_sub
        or selection.terminal_ref.manifest_profile_sha256 is None
    ):
        return None
    return selection


def _native_payload(
    store: ArtifactStore,
    ref: ArtifactRef,
    *,
    source: TerminalCoreRunSource,
    adapter_component: str | None = None,
) -> dict[str, Any]:
    if ref.manifest_profile_sha256 is None or ref.media_type != "application/json":
        raise ValueError("measurement requires an exact native owner profile")
    manifest = store.get_manifest(ref)
    finished = source.manifest.finished_at
    tenant_context = manifest.tenant_context
    owner = manifest.producer
    selected_producer = source.manifest.producer
    byte_limit = (
        _MAXIMUM_GROUNDING_ATTEMPT_BYTES if ref.kind == _GROUNDING_EFFORT else _MAXIMUM_OWNER_BYTES
    )
    if (
        finished is None
        or manifest.byte_size > byte_limit
        or manifest.kind != ref.kind
        or owner is None
        or selected_producer is None
        or not source.manifest.started_at <= manifest.created_at <= finished
        or (
            tenant_context is not None
            and (
                tenant_context.tenant_id != source.tenant_id
                or tenant_context.cell_id != source.cell_id
            )
        )
    ):
        raise ValueError("measurement lies outside its native run scope")
    if adapter_component is not None:
        # The legacy adapter omits tenant/Git metadata. Use this exception only
        # for the exact selected native output of the admitted Core terminal run.
        compatible = (
            ref.kind == _ADAPTER_REPORT
            and ref in source.manifest.outputs
            and str(owner.component) == adapter_component
            and owner.version == SCIENTIST_NODE_ADAPTER_RULE_VERSION
            and (owner.git is None or owner.git == selected_producer.git)
        )
    else:
        expected_owner = _OWNER_COMPONENTS.get(ref.kind, str(selected_producer.component))
        compatible = (
            tenant_context is not None
            and owner.git is not None
            and not owner.git.dirty
            and owner.git == selected_producer.git
            and str(owner.component) == expected_owner
        )
    if not compatible:
        raise ValueError("measurement lies outside its native owner profile")
    raw = store.get_bytes(ref)
    if len(raw) != manifest.byte_size or f"sha256:{sha256(raw).hexdigest()}" != str(
        ref.artifact_id
    ):
        raise ValueError("measurement bytes do not match the selected owner artifact")
    data = read_core_json_artifact(store, ref, raw_payload_bytes=raw).value
    if not isinstance(data, dict):
        raise ValueError("native owner artifact must be an object")
    return data


def _one_owner_payload(
    store: ArtifactStore,
    refs: list[ArtifactRef],
    kind: str,
    *,
    source: TerminalCoreRunSource,
) -> tuple[ArtifactRef, dict[str, Any]]:
    selected = [ref for ref in refs if ref.kind == kind]
    if len(selected) != 1:
        raise ValueError("native run needs one selected owner artifact of this kind")
    ref = selected[0]
    return ref, _native_payload(store, ref, source=source)


def _adapter_counts(
    store: ArtifactStore, source: TerminalCoreRunSource
) -> tuple[tuple[int, int], tuple[ArtifactRef, ...]]:
    roster_ref, roster_data = _one_owner_payload(
        store, source.manifest.inputs, _ADAPTER_ROSTER, source=source
    )
    obligation_ref, raw_obligation = _one_owner_payload(
        store, source.manifest.inputs, _ADAPTER_OBLIGATION, source=source
    )
    roster = _AdapterRoster.model_validate(roster_data)
    obligation = _AdapterObligation.model_validate(raw_obligation)
    candidate = roster.declared_candidate
    output_key = ARTIFACT_POLICY_REQUEST_FRAME_REF
    lattice_bytes = DEFAULT_SOURCE_TRUTH_LATTICE_PATH.read_bytes()
    if (
        roster.invocation_ids != (obligation.invocation_id,)
        or roster.workflow_id != _POLICY_REQUEST_WORKFLOW
        or candidate.legacy_alias != "plan_policy_request"
        or roster.selected_applicable_families != (obligation.field_family,)
        or f"sha256:{sha256(lattice_bytes).hexdigest()}" != roster.lattice_sha256
        or obligation.adapter_id != candidate.adapter_id
        or obligation.expected_output_keys != (output_key,)
        or roster.native_input not in source.manifest.inputs
        or roster.native_input.kind != "scholar.research_intent"
    ):
        raise ValueError("adapter run differs from its frozen native obligation")
    current = build_workflow_playbook_registry().playbooks[_POLICY_REQUEST_WORKFLOW]
    if candidate not in current.steps:
        raise ValueError("the selected adapter is no longer the registered built-in")
    reports = [ref for ref in source.manifest.outputs if ref.kind == _ADAPTER_REPORT]
    if len(reports) != 1:
        raise ValueError("adapter run does not contain one selected conformance result")
    report_ref = reports[0]
    report = AdapterConformanceResult.model_validate(
        _native_payload(store, report_ref, source=source, adapter_component=candidate.node_id)
    )
    if (
        report.rule_version != SCIENTIST_NODE_ADAPTER_RULE_VERSION
        or report.adapter_id != candidate.adapter_id
        or report.invocation_id != obligation.invocation_id
        or report.contract_hash != candidate.adapter_contract_hash
        or report.node_spec_hash != candidate.node_spec_hash
        or not report.smoke_attempted
        or report.smoke_status != "completed"
        or len(report.input_bindings) != 1
        or len(report.source_output_bindings) != 1
        or len(report.output_bindings) != 1
    ):
        raise ValueError("adapter semantics have no complete observed denominator")
    native_input = report.input_bindings[0]
    frame_binding = report.source_output_bindings[0]
    output_binding = report.output_bindings[0]
    frame_path = f"{output_key}.artifacts_index_value"
    if (
        native_input.path != "inputs.research_intent_ref"
        or native_input.artifact_ref != roster.native_input
        or (frame_binding.path, frame_binding.artifact_ref.kind)
        != (frame_path, "scientist.policy_request_frame")
        or (output_binding.path, output_binding.artifact_ref.kind)
        != (output_key, "gy.legacy_node_candidate")
    ):
        raise ValueError("adapter bindings do not match the registered output")
    verify_adapter_artifact_binding(store, native_input, roster.native_input)
    proof_refs = [roster_ref, obligation_ref, report_ref, roster.native_input]
    readback = {}
    for binding in (frame_binding, output_binding):
        matches = [
            candidate_ref
            for candidate_ref in source.manifest.outputs
            if candidate_ref.artifact_id == binding.artifact_ref.artifact_id
            and candidate_ref.kind == binding.artifact_ref.kind
            and candidate_ref.media_type == binding.artifact_ref.media_type
        ]
        if len(matches) != 1:
            raise ValueError("adapter body is not selected by the terminal run")
        selected = matches[0]
        readback[binding.path] = verify_adapter_artifact_binding(store, binding, selected)
        proof_refs.append(selected)
    frame_raw, _ = readback[frame_path]
    PolicyRequestFrame.model_validate(
        read_core_json_artifact(store, proof_refs[-2], raw_payload_bytes=frame_raw).value
    )
    candidate_raw, candidate_manifest = readback[output_key]
    # PlanPolicyRequest assigns this output to artifacts_index and returns ok.
    # Rebuild its exact runtime surface from the selected frame and native ABI.
    recomputed = recompute_adapter_candidate_preservation(
        node_id=candidate.node_id,
        expected_runtime_payload={
            "output_key": output_key,
            "outcome_status": "ok",
            "state_present": False,
            "state_value": None,
            "artifacts_index_present": True,
            "artifacts_index_value": frame_binding.artifact_ref.model_dump(
                mode="json", exclude_none=True
            ),
        },
        lineage=[native_input, frame_binding],
        raw=candidate_raw,
        manifest=candidate_manifest,
    )
    losses = [{"output_key": output_key, **item} for item in recomputed.to_blocking_failures()]
    marker_fields = ("output_key", "adapter_path", "field_family", "code", "lost_fields")
    native_markers = [
        tuple(item.get(field) for field in marker_fields) for item in report.preservation_failures
    ]
    if (
        recomputed.checked_field_families != (obligation.field_family,)
        or report.passed != (recomputed.status == "pass")
        or report.failures != ([f"adapter_preservation_failed:{output_key}"] if losses else [])
        or native_markers != [tuple(item.get(field) for field in marker_fields) for item in losses]
    ):
        raise ValueError("adapter report disagrees with recomputed native preservation")
    return (int(bool(losses)), 1), tuple(proof_refs)


def _promotion_counts(
    store: ArtifactStore, source: TerminalCoreRunSource
) -> tuple[tuple[int, int], tuple[ArtifactRef, ...]]:
    input_ref, input_data = _one_owner_payload(
        store, source.manifest.inputs, _G4_INPUT, source=source
    )
    output_ref, output_data = _one_owner_payload(
        store, source.manifest.outputs, _G4_OUTPUT, source=source
    )
    from polisyos.runtime.quality.proving_ground.governed_promotion_gate import (
        LAYER3_G4_RULE_VERSION,
        LAYER3_G4_SCHEMA_VERSION,
        Layer3G4PromotionInputSet,
        Layer3G4PromotionRecord,
        build_g4_governance_throughput_delta,
    )

    inputs = Layer3G4PromotionInputSet.model_validate(input_data)
    expected = {
        f"g4-promotion-record:{request.get('request_id')}": (
            request.get("case_id"),
            request.get("candidate_ref"),
            request.get("promotion_scope"),
        )
        for request in inputs.promotion_requests
    }
    if (
        not expected
        or len(expected) != len(inputs.promotion_requests)
        or inputs.schema_version != LAYER3_G4_SCHEMA_VERSION
        or inputs.rule_version != LAYER3_G4_RULE_VERSION
        or output_data.get("schema_version") != LAYER3_G4_SCHEMA_VERSION
        or output_data.get("rule_version") != LAYER3_G4_RULE_VERSION
    ):
        raise ValueError("promotion run has no exact native denominator")
    rows = tuple(
        Layer3G4PromotionRecord.model_validate(row) for row in output_data["promotion_records"]
    )
    actual = {
        row.promotion_record_id: (row.case_id, row.candidate_ref, row.promotion_scope)
        for row in rows
    }
    if (
        len(actual) != len(rows)
        or actual != expected
        or any(row.rule_version != LAYER3_G4_RULE_VERSION for row in rows)
    ):
        raise ValueError("promotion inputs and terminal outcomes do not have the same roster")
    delta = build_g4_governance_throughput_delta(rows)
    return (delta.admitted_count, len(expected)), (input_ref, output_ref)


def _demand_counts(
    store: ArtifactStore, source: TerminalCoreRunSource
) -> tuple[dict[DemandReadingId, tuple[int, int]], tuple[ArtifactRef, ...]]:
    output_ref, output_data = _one_owner_payload(
        store, source.manifest.outputs, _G6_OUTPUT, source=source
    )
    from polisyos.runtime.quality.proving_ground.bounded_request_agent import (
        G6_RULE_VERSION,
        G6_SCHEMA_VERSION,
        Layer3G6AgentRunRecord,
        Layer3G6RequestEnvelope,
        build_g6_demand_pull_vs_abstention_delta,
    )

    if (
        output_data.get("schema_version") != G6_SCHEMA_VERSION
        or output_data.get("rule_version") != G6_RULE_VERSION
    ):
        raise ValueError("demand owner output version differs")
    input_refs = tuple(ref for ref in source.manifest.inputs if ref.kind == _G6_INPUT)
    inputs = tuple(
        Layer3G6RequestEnvelope.model_validate(_native_payload(store, ref, source=source))
        for ref in input_refs
    )
    expected = {row.request_id: row.model_dump(exclude={"request_received_at"}) for row in inputs}
    rows = tuple(
        Layer3G6AgentRunRecord.model_validate(row) for row in output_data["agent_run_records"]
    )
    actual = {
        row.request_id: row.request_envelope.model_dump(exclude={"request_received_at"})
        for row in rows
    }
    start, finish = source.manifest.started_at, source.manifest.finished_at
    if finish is None or any(
        envelope.request_received_at.utcoffset() is None
        or not start <= envelope.request_received_at.replace(microsecond=0) <= finish
        for envelope in (*inputs, *(row.request_envelope for row in rows))
    ):
        raise ValueError("demand observations do not match the native run window")
    if (
        not expected
        or len(expected) != len(inputs)
        or len(actual) != len(rows)
        or actual != expected
    ):
        raise ValueError("demand inputs and native outcomes do not have the same roster")
    if any(
        row.request_id != row.result_projection.request_id
        or row.request_id != row.request_envelope.request_id
        or row.raw_request_fingerprint != row.request_envelope.raw_request_fingerprint
        or row.outcome != row.result_projection.outcome
        for row in rows
    ):
        raise ValueError("demand record does not bind its native request and result")
    delta = build_g6_demand_pull_vs_abstention_delta(
        request_count=len(expected),
        g5_routed_count=sum(
            row.g5_invocation_plan.g5_conversion_record_ref is not None for row in rows
        ),
        g5_grounded_result_count=sum(row.outcome == "g5_grounded_result" for row in rows),
        g5_grounded_abstention_count=sum(row.outcome == "g5_grounded_abstention" for row in rows),
        g5_unchanged_blocker_count=sum(row.outcome == "g5_unchanged_blocker" for row in rows),
        out_of_envelope_abstention_count=sum(
            row.outcome == "out_of_envelope_grounded_abstention" for row in rows
        ),
        demand_source_refs=tuple(
            ref for row in rows for ref in row.grounding_demand_record.demand_signal_refs
        ),
    )
    if delta.status != "pass":
        raise ValueError("demand denominator remains unestablished")
    return {
        "routed": (delta.counts["g5_routed_count"], len(expected)),
        "grounded_result": (delta.counts["g5_grounded_result_count"], len(expected)),
        "grounded_abstention": (delta.counts["g5_grounded_abstention_count"], len(expected)),
        "unchanged_blocker": (delta.counts["g5_unchanged_blocker_count"], len(expected)),
        "out_of_envelope_abstention": (
            delta.counts["out_of_envelope_abstention_count"],
            len(expected),
        ),
    }, (*input_refs, output_ref)


def _grounding_observation(
    store: ArtifactStore, source: TerminalCoreRunSource
) -> tuple[GroundingEffortReading, tuple[str, ...]]:
    roster_ref, roster = _one_owner_payload(
        store, source.manifest.inputs, _GROUNDING_ROSTER, source=source
    )
    before_ref, before = _one_owner_payload(
        store, source.manifest.inputs, _GROUNDING_CENSUS, source=source
    )
    after_ref, after = _one_owner_payload(
        store, source.manifest.outputs, _GROUNDING_CENSUS, source=source
    )
    attempt_ref, attempt = _one_owner_payload(
        store, source.manifest.outputs, _GROUNDING_EFFORT, source=source
    )
    if roster.get("run_id") != source.run_id:
        raise ValueError("grounding roster belongs to a different native run")
    from polisyos.runtime.quality.grounding_effort import recompute_grounding_effort

    observation = recompute_grounding_effort(
        roster=roster, before=before, after=after, attempt=attempt
    )
    start, finish = source.manifest.started_at, source.manifest.finished_at
    # Core records second-granularity bounds while the measurement preserves subsecond timing.
    if (
        finish is None
        or observation.window_start.utcoffset() is None
        or observation.window_end.utcoffset() is None
        or not start
        <= observation.window_start.replace(microsecond=0)
        <= observation.window_end.replace(microsecond=0)
        <= finish
    ):
        raise ValueError("grounding observation lies outside its native run window")
    refs = (source.manifest_ref, roster_ref, before_ref, after_ref, attempt_ref)
    identities = tuple(f"{ref.artifact_id}@{ref.manifest_profile_sha256}" for ref in refs)
    return observation, (*identities, observation.scope_ref)


def read_cycle_board_local_observation(
    root: Path,
    selection_digest: str,
    *,
    scope: AccessScope,
    issuer: str | None = None,
    store: ArtifactStore,
    core_runs_root: Path,
) -> CycleBoardLocalObservation | None:
    """Reopen the assigned reader's selected terminal run and available native observations."""
    selection = _select_run(root, selection_digest, scope, issuer)
    if selection is None:
        return None
    try:
        source = load_terminal_core_run_source(
            store=store, core_runs_root=core_runs_root, run_id=selection.run_id
        )
    except (OSError, ValueError, RuntimeError):
        return CycleBoardLocalObservation()
    manifest = source.manifest
    git = manifest.producer.git if manifest.producer is not None else None
    if (
        source.tenant_id != scope.tenant_id
        or source.cell_id != scope.cell_id
        or artifact_ref_identity_key(source.manifest_ref)
        != artifact_ref_identity_key(selection.terminal_ref)
        or git is None
        or git.dirty
        or git.commit != selection.source_commit
        or manifest.status != "ok"
        or manifest.finished_at is None
    ):
        return CycleBoardLocalObservation()
    adapter = None
    promotion = None
    demand = {}
    bound_refs = [source.manifest_ref]
    grounding = None
    grounding_refs: tuple[str, ...] = ()
    with suppress(OSError, ValueError, RuntimeError, KeyError, TypeError):
        grounding, grounding_refs = _grounding_observation(store, source)
    try:
        adapter, refs = _adapter_counts(store, source)
        bound_refs.extend(refs)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        pass
    try:
        promotion, refs = _promotion_counts(store, source)
        bound_refs.extend(refs)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        pass
    try:
        demand, refs = _demand_counts(store, source)
        bound_refs.extend(refs)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        pass
    return CycleBoardLocalObservation(
        window_start=manifest.started_at.isoformat(),
        window_end=manifest.finished_at.isoformat(),
        adapter_counts=adapter,
        promotion_counts=promotion,
        demand_counts=demand,
        source_refs=tuple(str(ref.artifact_id) for ref in bound_refs),
        grounding_effort=grounding,
        grounding_source_refs=grounding_refs,
    )
