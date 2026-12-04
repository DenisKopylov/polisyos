"""Compose one selected local design workspace from its run and rollout owners."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    InputRef,
    ProducerInfo,
    PutOptions,
    ReadOnlyFileSystemCAS,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import fingerprint
from polisyos.core.contracts import DataSnapshot
from polisyos.core.security import (
    get_current_access_scope_or_none,
    get_current_cell_id,
    get_current_tenant_id,
)
from polisyos.core.trace import RunTerminality
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.services.run_paper_case_record import RunBoundDesignRecordResolver
from polisyos.runtime.quality.rollout_evaluation import (
    RolloutEvaluationRead,
    RolloutEvaluationTrust,
    execute_rollout_evaluation,
    read_rollout_evaluation,
    read_rollout_revision_pair,
)
from polisyos.scientist.evidence.claims import (
    CLAIM_LEDGER_V2_KIND,
    CLAIM_LEDGER_V2_SCHEMA_NAME,
    CLAIM_LEDGER_V2_SCHEMA_VERSION,
    AppendOnlyClaimLedger,
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
    DecisionReadiness,
    persist_initial_candidate_claim_ledger,
)
from polisyos.scientist.policy_design import PolicySlice

RUN_DESIGN_WORKSPACE_PROFILE_ENV = "POLISYOS_RUNTIME_DESIGN_WORKSPACE_PROFILE"
_SELECTION_KIND = "runtime.design_workspace_launch_selection"
_SELECTION_SCHEMA = SchemaInfo(name=_SELECTION_KIND, version="1")
_WORKSPACE_PRODUCER = ProducerInfo(component="polisyos.runtime.run_design_workspace", version="1")

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.pdc import Layer2S2DesignSearchInput
    from polisyos.runtime.http.services.run_index import IndexedRunRecord
    from polisyos.runtime.quality.rollout_evaluation import RolloutArmAssessment


@dataclass(frozen=True, kw_only=True)
class RunDesignWorkspaceProfile:
    """Owner-installed local selection. Requests cannot choose the source or trust."""

    owner: str
    tenant_id: str
    cell_id: str
    run_id: str
    case_id: str
    scope: PolicySlice
    rollout_store: FileSystemCAS | ReadOnlyFileSystemCAS
    rollout_ref: ArtifactRef
    counterexample_ref: ArtifactRef
    rollout_trust: RolloutEvaluationTrust
    comparison_claim_id: str
    counterexample_claim_id: str
    launch_source_ref: ArtifactRef | None = None
    executor_subjects: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        values = (
            self.owner,
            self.tenant_id,
            self.cell_id,
            self.run_id,
            self.case_id,
            self.comparison_claim_id,
            self.counterexample_claim_id,
            *self.executor_subjects,
        )
        if any(not value or value != value.strip() for value in values):
            raise ValueError("design workspace profile requires explicit normalized identities")
        if self.comparison_claim_id == self.counterexample_claim_id:
            raise ValueError("design workspace claims must identify distinct roles")
        if (
            not self.rollout_ref.manifest_profile_sha256
            or not self.counterexample_ref.manifest_profile_sha256
            or artifact_ref_identity_key(self.rollout_ref)
            == artifact_ref_identity_key(self.counterexample_ref)
        ):
            raise ValueError("design workspace requires two distinct exact rollout editions")
        if (
            self.launch_source_ref is not None
            and not self.launch_source_ref.manifest_profile_sha256
        ):
            raise ValueError("design workspace launch requires an exact input view")


class _Projection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DesignWorkspaceLaunchSelection(_Projection):
    """One operator question and the exact locally admitted source for its calculation."""

    base_run_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    source_ref: ArtifactRef
    rollout_ref: ArtifactRef
    counterexample_ref: ArtifactRef
    scenario: Literal["opening", "counterexample"]
    question: str = Field(min_length=1, max_length=10000)
    evaluated_ref: ArtifactRef | None = None

    @property
    def intent_ref(self) -> str:
        """Return a stable identity for the question and its exact input selection."""
        return fingerprint(self, prefix=True)


@dataclass(frozen=True)
class PreparedDesignWorkspaceLaunch:
    """An owner-bound selection with both natively recomputed rollout editions."""

    selection: DesignWorkspaceLaunchSelection
    profile: RunDesignWorkspaceProfile
    opening: RolloutEvaluationRead
    counterexample: RolloutEvaluationRead


class _LocalProfileFile(_Projection):
    schema_version: Literal["polisyos.runtime.run_design_workspace.local_profile.v1"]
    owner: str
    tenant_id: str
    cell_id: str
    run_id: str
    case_id: str
    scope: PolicySlice
    rollout_store_root: Path
    rollout_ref: ArtifactRef
    counterexample_ref: ArtifactRef
    rollout_trust: RolloutEvaluationTrust
    comparison_claim_id: str
    counterexample_claim_id: str
    launch_source_ref: ArtifactRef | None = None
    executor_subjects: frozenset[str] = frozenset()


def load_run_design_workspace_profile(path: Path) -> RunDesignWorkspaceProfile:
    """Load one bounded, read-only local selection under the app's dev startup gate."""
    limit = 64 * 1024
    if not path.is_file():
        raise ValueError("design workspace profile must be an existing regular file")
    with path.open("rb") as stream:
        payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("design workspace profile exceeds the local file size limit")
    selected = _LocalProfileFile.model_validate_json(payload)
    if not selected.rollout_store_root.is_absolute():
        raise ValueError("design workspace requires an absolute rollout store root")
    store = FileSystemCAS.open_existing_read_only(selected.rollout_store_root)
    return RunDesignWorkspaceProfile(
        owner=selected.owner,
        tenant_id=selected.tenant_id,
        cell_id=selected.cell_id,
        run_id=selected.run_id,
        case_id=selected.case_id,
        scope=selected.scope,
        rollout_store=store,
        rollout_ref=selected.rollout_ref,
        counterexample_ref=selected.counterexample_ref,
        rollout_trust=selected.rollout_trust,
        comparison_claim_id=selected.comparison_claim_id,
        counterexample_claim_id=selected.counterexample_claim_id,
        launch_source_ref=selected.launch_source_ref,
        executor_subjects=selected.executor_subjects,
    )


def _matches_selection(
    profile: RunDesignWorkspaceProfile, selection: DesignWorkspaceLaunchSelection
) -> bool:
    return (
        profile.launch_source_ref is not None
        and (profile.run_id, profile.case_id) == (selection.base_run_id, selection.case_id)
        and artifact_ref_identity_key(profile.launch_source_ref)
        == artifact_ref_identity_key(selection.source_ref)
        and artifact_ref_identity_key(profile.rollout_ref)
        == artifact_ref_identity_key(selection.rollout_ref)
        and artifact_ref_identity_key(profile.counterexample_ref)
        == artifact_ref_identity_key(selection.counterexample_ref)
    )


def prepare_design_workspace_launch(
    *,
    profiles: tuple[RunDesignWorkspaceProfile, ...],
    store: FileSystemCAS,
    base_run_id: object,
    search_input: Layer2S2DesignSearchInput,
    workflow_source: ArtifactRef,
    scenario: object,
    question: object,
    spillover_fraction: str | None,
) -> PreparedDesignWorkspaceLaunch:
    """Resolve the selected local profile, refusing a changed case, scope, or source."""
    owner = (get_current_tenant_id(), get_current_cell_id())
    candidates = [
        profile
        for profile in profiles
        if (
            (profile.tenant_id, profile.cell_id) == owner
            and profile.run_id == base_run_id
            and profile.case_id == search_input.case_id
            and profile.launch_source_ref is not None
        )
    ]
    if len(candidates) != 1:
        raise ValueError("design_workspace_launch_profile_not_established")
    profile = candidates[0]
    selection = DesignWorkspaceLaunchSelection.model_validate(
        {
            "base_run_id": base_run_id,
            "case_id": search_input.case_id,
            "source_ref": workflow_source,
            "rollout_ref": profile.rollout_ref,
            "counterexample_ref": profile.counterexample_ref,
            "scenario": scenario,
            "question": question.strip() if isinstance(question, str) else question,
        }
    )
    if not _matches_selection(profile, selection) or not store.verify(workflow_source).ok:
        raise ValueError("design_workspace_launch_source_changed")
    opening, counterexample = _read_comparison_pair(profile)
    if opening is None or counterexample is None:
        raise ValueError("design_workspace_launch_rollout_unavailable")
    if opening.incumbent_ref is None:
        raise ValueError("design_workspace_launch_incumbent_unavailable")
    from polisyos.runtime.quality.data_snapshot_lineage import validate_data_snapshot_owner_lineage
    from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
    from polisyos.runtime.quality.world_model_record import (
        load_world_model_record,
        world_model_artifact_views,
    )

    baseline = read_temporal_policy_baseline(
        store, opening.incumbent_ref, trust=profile.rollout_trust.trajectory.incumbent
    )
    world = load_world_model_record(store, baseline.request.world_ref)
    snapshot_ref = world_model_artifact_views(world).data_snapshot_ref
    if snapshot_ref is not None and not snapshot_ref.manifest_profile_sha256:
        snapshot_ref = snapshot_ref.model_copy(
            update={
                "manifest_profile_sha256": artifact_manifest_profile_sha256(
                    store.get_manifest(snapshot_ref)
                )
            }
        )
    if snapshot_ref is None or artifact_ref_identity_key(
        workflow_source
    ) != artifact_ref_identity_key(snapshot_ref):
        raise ValueError("design_workspace_launch_world_snapshot_mismatch")
    snapshot = validate_core_model_json_artifact(DataSnapshot, store, workflow_source)
    validate_data_snapshot_owner_lineage(store, workflow_source, snapshot)
    if spillover_fraction is not None:
        if selection.scenario != "counterexample":
            raise ValueError("design_workspace_spillover_requires_counterexample_scenario")
        from polisyos.runtime.quality.rollout_evaluation import RolloutEvaluationProfile

        profile_values = {
            **opening.request.profile.model_dump(),
            "intergroup_spillover_fraction": spillover_fraction,
        }
        assumptions = RolloutEvaluationProfile.model_validate(profile_values)
        request = opening.request.model_copy(
            update={
                "profile": assumptions,
                "as_of": counterexample.request.as_of,
                "previous_ref": opening.result_ref,
            }
        )
        evaluated_ref = execute_rollout_evaluation(store, request, trust=profile.rollout_trust)
        counterexample = read_rollout_evaluation(store, evaluated_ref, trust=profile.rollout_trust)
        selection = selection.model_copy(update={"evaluated_ref": evaluated_ref})
    return PreparedDesignWorkspaceLaunch(selection, profile, opening, counterexample)


def persist_design_workspace_launch_claims(
    store: FileSystemCAS,
    launch: PreparedDesignWorkspaceLaunch,
    *,
    run_id: str,
    s2_binding_ref: ArtifactRef,
) -> tuple[ArtifactRef, ArtifactRef]:
    """Persist the selected question and two evidence-bound candidate Claims for this run."""
    profile = launch.profile
    selection = launch.selection
    if (get_current_tenant_id(), get_current_cell_id()) != (profile.tenant_id, profile.cell_id):
        raise ValueError("design_workspace_launch_owner_changed")
    counter_ref = selection.evaluated_ref or selection.counterexample_ref
    selection_ref = store.put_json(
        selection,
        PutOptions(
            kind=_SELECTION_KIND,
            media_type="application/json",
            schema=_SELECTION_SCHEMA,
            producer=_WORKSPACE_PRODUCER,
            inputs=_workspace_selection_inputs(selection, s2_binding_ref),
        ),
        return_selected_profile=True,
    )
    selected, rival = (
        (launch.opening, launch.counterexample)
        if selection.scenario == "opening"
        else (launch.counterexample, launch.opening)
    )
    ledger = ClaimLedger(
        run_id=run_id,
        source_artifact_refs=[selection_ref, s2_binding_ref, selection.rollout_ref, counter_ref],
        claims=[
            ClaimRecord(
                run_id=run_id,
                normalized_subject=selection.case_id,
                claim_id=profile.comparison_claim_id,
                claim_type=ClaimType.IMPLEMENTATION,
                text=(
                    f"{selected.selected_strategy_id} is the candidate under the selected "
                    f"scenario, delivering to {selected.selected_arm.delivered_people} people. "
                    "The outcome effect is conditional on the stated assumptions."
                ),
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.INTERNAL_ONLY,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=[selection.rollout_ref, counter_ref, s2_binding_ref],
                provenance_ref=selection_ref,
            ),
            ClaimRecord(
                run_id=run_id,
                normalized_subject=selection.case_id,
                claim_id=profile.counterexample_claim_id,
                claim_type=ClaimType.CAUSAL,
                text=(
                    f"Under the alternative assumption the candidate is "
                    f"{rival.selected_strategy_id}. Verify the comparison group exposure "
                    "before drawing a causal conclusion."
                ),
                support_status=ClaimSupportStatus.CONTESTED,
                publishability=ClaimPublishability.REVIEW_REQUIRED,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=[selection.rollout_ref, counter_ref, s2_binding_ref],
                counterevidence_refs=[rival.result_ref],
                provenance_ref=selection_ref,
                blocked_reasons=["Comparison group exposure requires independent verification."],
            ),
        ],
    )
    ledger_ref = persist_initial_candidate_claim_ledger(
        store, ledger, producer=_WORKSPACE_PRODUCER, reason="Recomputed local rollout alternatives."
    )
    return selection_ref, ledger_ref


def read_design_workspace_edit_base(
    store: FileSystemCAS, launch: PreparedDesignWorkspaceLaunch
) -> ArtifactRef | None:
    """Retain the exact verified editable basis when it is in this run's owned CAS."""
    from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
    from polisyos.scientist.policy_design import read_current_policy_comparison

    incumbent = launch.opening.incumbent_ref
    if incumbent is None:
        return None
    trust = launch.profile.rollout_trust.trajectory.incumbent
    try:
        baseline = read_temporal_policy_baseline(store, incumbent, trust=trust)
        ref = baseline.request.reconstruction_ref
        if not ref.manifest_profile_sha256:
            ref = ref.model_copy(
                update={
                    "manifest_profile_sha256": artifact_manifest_profile_sha256(
                        store.get_manifest(ref)
                    )
                }
            )
        result = read_current_policy_comparison(store, ref, trust=trust)
    except (LookupError, OSError, RuntimeError, TypeError, ValueError):
        return None
    if result.comparison is None or result.comparison.request.case_id != launch.selection.case_id:
        return None
    return ref


class DesignWorkspaceAlternative(_Projection):
    """Feasibility and conditional study basis for one rollout option."""

    strategy_id: str
    route_status: Literal["feasible", "infeasible", "conditional"]
    assumed_incremental_effect: Decimal
    delivered_people: int
    cost_with_delay_minor: int
    limitations: tuple[str, ...]
    study_status: Literal["conditional", "underpowered", "unavailable"]
    study_reasons: tuple[str, ...]
    stop_condition: str
    next_signal: str


class DesignWorkspaceClaim(_Projection):
    """The run's recorded claim, with its original support and release states."""

    claim_id: str
    text: str
    support_status: ClaimSupportStatus
    publishability: ClaimPublishability
    counterevidence_refs: tuple[ArtifactRef, ...]
    blocked_reasons: tuple[str, ...]


class RunDesignWorkspaceProjection(_Projection):
    """Bundle completeness for local review under a selected rule and owner."""

    rule_version: Literal["run-design-workspace.v1"] = "run-design-workspace.v1"
    missing_input_policy: Literal["show-available-hold-release.v1"] = (
        "show-available-hold-release.v1"
    )
    authority_purpose: Literal["local_candidate_review"] = "local_candidate_review"
    run_id: str
    owner: str
    case_id: str
    scope: PolicySlice
    status: Literal["missing", "mixed", "complete"]
    missing_inputs: tuple[Literal["rollout", "comparison_claim", "counterexample_claim"], ...]
    run_manifest_ref: ArtifactRef | None = None
    claim_ledger_ref: ArtifactRef | None = None
    comparison_claim: DesignWorkspaceClaim | None = None
    counterexample_claim: DesignWorkspaceClaim | None = None
    counterexample_candidate_strategy_id: str | None = None
    rollout_ref: ArtifactRef | None = None
    incumbent_ref: ArtifactRef | None = None
    capacity_ref: ArtifactRef | None = None
    outcome_id: str | None = None
    outcome_unit: str | None = None
    currency: str | None = None
    candidate_strategy_id: str | None = None
    alternatives: tuple[DesignWorkspaceAlternative, ...]
    release_status: Literal["held_for_authorized_review"] = "held_for_authorized_review"


class RunDesignWorkspaceExecutorProjection(_Projection):
    """The appointed executor's candidate result and permitted preparation step."""

    rule_version: Literal["run-design-workspace-executor.v1"] = "run-design-workspace-executor.v1"
    authority_purpose: Literal["local_executor_preparation"] = "local_executor_preparation"
    run_id: str
    case_id: str
    scope: PolicySlice
    status: Literal["missing", "mixed", "complete"]
    run_manifest_ref: ArtifactRef
    claim_ledger_ref: ArtifactRef | None
    rollout_ref: ArtifactRef | None
    candidate_strategy_id: str | None
    outcome_id: str | None
    outcome_unit: str | None
    assumed_incremental_effect: Decimal | None
    stop_condition: str | None
    next_signal: str | None
    next_action: Literal["observe_for_review", "request_authorized_review"]
    release_status: Literal["held_for_authorized_review"] = "held_for_authorized_review"


RUN_DESIGN_WORKSPACE_MISSING_EXAMPLE = RunDesignWorkspaceProjection(
    run_id="R_example_local_district_access",
    owner="local-district-service-owner",
    case_id="district-access",
    scope=PolicySlice(district="north", group="resident", channel="counter"),
    status="missing",
    missing_inputs=("rollout", "comparison_claim", "counterexample_claim"),
    run_manifest_ref=ArtifactRef(
        artifact_id="sha256:" + "1" * 64,
        kind="core.run_manifest",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "2" * 64,
    ),
    alternatives=(),
)


def _project_alternative(arm: RolloutArmAssessment) -> DesignWorkspaceAlternative:
    return DesignWorkspaceAlternative(
        strategy_id=arm.strategy_id,
        route_status=arm.route_status,
        assumed_incremental_effect=arm.assumed_incremental_effect,
        delivered_people=arm.delivered_people,
        cost_with_delay_minor=arm.cost_with_delay_minor,
        limitations=arm.limitations,
        study_status=arm.study.identifiability_status,
        study_reasons=arm.study.reasons,
        stop_condition=arm.study.stop_condition,
        next_signal=arm.study.next_observable_signal,
    )


def _project_claim(claim: ClaimRecord | None) -> DesignWorkspaceClaim | None:
    if claim is None:
        return None
    return DesignWorkspaceClaim(
        claim_id=claim.claim_id,
        text=claim.text,
        support_status=claim.support_status,
        publishability=claim.publishability,
        counterevidence_refs=tuple(claim.counterevidence_refs),
        blocked_reasons=tuple(claim.blocked_reasons),
    )


def _read_ledger(
    store: ArtifactStore, roots: tuple[ArtifactRef, ...], run_id: str
) -> tuple[ArtifactRef | None, tuple[ClaimRecord, ...]]:
    refs = tuple(ref for ref in roots if ref.kind == CLAIM_LEDGER_V2_KIND)
    if len(refs) != 1 or not refs[0].manifest_profile_sha256:
        return None, ()
    ref = refs[0]
    try:
        schema = SchemaInfo(
            name=CLAIM_LEDGER_V2_SCHEMA_NAME, version=CLAIM_LEDGER_V2_SCHEMA_VERSION
        )
        if store.get_manifest(ref).artifact_schema != schema:
            return None, ()
        ledger = validate_core_model_json_artifact(AppendOnlyClaimLedger, store, ref)
    except (LookupError, OSError, RuntimeError, TypeError, ValueError):
        return None, ()
    if ledger.run_id != run_id:
        return None, ()
    return ref, tuple(ledger.current_claims)


def _read_rollout(
    profile: RunDesignWorkspaceProfile, ref: ArtifactRef
) -> RolloutEvaluationRead | None:
    try:
        # The native replay uses the read-only facade's manifest, byte, and signature operations.
        result = read_rollout_evaluation(
            cast("FileSystemCAS", profile.rollout_store), ref, trust=profile.rollout_trust
        )
    except (LookupError, OSError, RuntimeError, TypeError, ValueError):
        return None
    return result if (result.case_id, result.scope) == (profile.case_id, profile.scope) else None


def _read_comparison_pair(
    profile: RunDesignWorkspaceProfile,
) -> tuple[RolloutEvaluationRead | None, RolloutEvaluationRead | None]:
    try:
        opening, counterexample = read_rollout_revision_pair(
            cast("FileSystemCAS", profile.rollout_store),
            profile.counterexample_ref,
            previous_ref=profile.rollout_ref,
            trust=profile.rollout_trust,
        )
    except (LookupError, OSError, RuntimeError, TypeError, ValueError):
        return None, None
    if (
        (opening.case_id, opening.scope)
        == (counterexample.case_id, counterexample.scope)
        == (
            profile.case_id,
            profile.scope,
        )
    ):
        return opening, counterexample
    return None, None


def _workspace_selection_inputs(
    selection: DesignWorkspaceLaunchSelection, s2_binding_ref: ArtifactRef
) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(ref, role=role)
        for role, ref in (
            ("selected_source", selection.source_ref),
            ("selected_rollout", selection.rollout_ref),
            ("counterexample_rollout", selection.evaluated_ref or selection.counterexample_ref),
            ("s2_run_binding", s2_binding_ref),
        )
    ]


def _read_launch_selection(
    store: ArtifactStore, ref: ArtifactRef, *, s2_binding_ref: ArtifactRef
) -> DesignWorkspaceLaunchSelection | None:
    if not ref.manifest_profile_sha256:
        return None
    try:
        manifest = store.get_manifest(ref)
        if (
            manifest.artifact_schema != _SELECTION_SCHEMA
            or manifest.producer != _WORKSPACE_PRODUCER
        ):
            return None
        selection = validate_core_model_json_artifact(DesignWorkspaceLaunchSelection, store, ref)
        if list(manifest.inputs or ()) != _workspace_selection_inputs(selection, s2_binding_ref):
            return None
        return selection
    except (LookupError, OSError, RuntimeError, TypeError, ValueError):
        return None


def read_run_design_workspace(
    run: IndexedRunRecord,
    *,
    store: ArtifactStore,
    core_runs_root: Path,
    profiles: tuple[RunDesignWorkspaceProfile, ...],
) -> RunDesignWorkspaceProjection | None:
    """Read exact same-run claims and replay the reviewer workspace."""

    return _read_selected_workspace(
        run, store=store, core_runs_root=core_runs_root, profiles=profiles, audience="reviewer"
    )


def read_run_design_workspace_executor(
    run: IndexedRunRecord,
    *,
    store: ArtifactStore,
    core_runs_root: Path,
    profiles: tuple[RunDesignWorkspaceProfile, ...],
) -> RunDesignWorkspaceExecutorProjection | None:
    """Project the same verified edition within an explicit executor appointment."""
    workspace = _read_selected_workspace(
        run, store=store, core_runs_root=core_runs_root, profiles=profiles, audience="executor"
    )
    if workspace is None or workspace.run_manifest_ref is None:
        return None
    selected = next(
        (
            option
            for option in workspace.alternatives
            if workspace.status == "complete"
            and option.strategy_id == workspace.candidate_strategy_id
            and option.route_status != "infeasible"
        ),
        None,
    )
    return RunDesignWorkspaceExecutorProjection(
        run_id=workspace.run_id,
        case_id=workspace.case_id,
        scope=workspace.scope,
        status=workspace.status,
        run_manifest_ref=workspace.run_manifest_ref,
        claim_ledger_ref=workspace.claim_ledger_ref,
        rollout_ref=workspace.rollout_ref,
        candidate_strategy_id=selected.strategy_id if selected is not None else None,
        outcome_id=workspace.outcome_id,
        outcome_unit=workspace.outcome_unit,
        assumed_incremental_effect=(
            selected.assumed_incremental_effect if selected is not None else None
        ),
        stop_condition=selected.stop_condition if selected is not None else None,
        next_signal=selected.next_signal if selected is not None else None,
        next_action=("observe_for_review" if selected is not None else "request_authorized_review"),
    )


def _read_selected_workspace(
    run: IndexedRunRecord,
    *,
    store: ArtifactStore,
    core_runs_root: Path,
    profiles: tuple[RunDesignWorkspaceProfile, ...],
    audience: Literal["reviewer", "executor"],
) -> RunDesignWorkspaceProjection | None:
    """Resolve one exact bundle without lending it release authority."""
    scope = get_current_access_scope_or_none()
    permission = (
        RuntimePermission.RUNS_REVIEW if audience == "reviewer" else RuntimePermission.RUNS_VIEW
    )
    if (
        not profiles
        or scope is None
        or run.source_kind != "core_run"
        or run.summary.run_terminality != RunTerminality.TERMINAL
        or not (scope.user_sub or scope.spiffe_id)
        or (scope.tenant_id, scope.cell_id) != (run.details.tenant_id, run.details.cell_id)
        or permission not in permissions_for_roles(scope.roles)
    ):
        return None
    try:
        resolved = RunBoundDesignRecordResolver(store, core_runs_root).resolve(run.details.run_id)
    except (LookupError, OSError, RuntimeError, TypeError, ValueError):
        return None
    terminal = resolved.terminal_source
    if (terminal.tenant_id, terminal.cell_id) != (scope.tenant_id, scope.cell_id):
        return None

    outputs = tuple(terminal.manifest.outputs)
    launch_refs = [ref for ref in outputs if ref.kind == _SELECTION_KIND]
    selection = None
    if launch_refs:
        if len(launch_refs) != 1:
            return None
        selection = _read_launch_selection(
            store, launch_refs[0], s2_binding_ref=resolved.binding_ref
        )
        if (
            selection is None
            or selection.case_id != resolved.binding.case_id
            or selection.source_ref not in terminal.manifest.inputs
            or (selection.evaluated_ref is not None and selection.evaluated_ref not in outputs)
        ):
            return None
    selections = [
        profile
        for profile in profiles
        if (profile.tenant_id, profile.cell_id, profile.case_id)
        == (scope.tenant_id, scope.cell_id, resolved.binding.case_id)
        and (
            _matches_selection(profile, selection)
            if selection is not None
            else profile.run_id == terminal.run_id
        )
    ]
    if len(selections) != 1:
        return None
    profile = selections[0]
    if audience == "executor" and (
        scope.user_sub is None or scope.user_sub not in profile.executor_subjects
    ):
        return None

    ledger_ref, claims = _read_ledger(store, outputs, terminal.run_id)
    if launch_refs:
        try:
            if (
                ledger_ref is not None
                and store.get_manifest(ledger_ref).producer != _WORKSPACE_PRODUCER
            ):
                ledger_ref, claims = None, ()
        except (LookupError, OSError, RuntimeError, TypeError, ValueError):
            ledger_ref, claims = None, ()
        claims = tuple(
            claim
            for claim in claims
            if claim.provenance_ref == launch_refs[0]
            and resolved.binding_ref in claim.evidence_refs
        )
    selected_ref = artifact_ref_identity_key(profile.rollout_ref)
    by_id = {
        claim.claim_id: claim
        for claim in claims
        if claim.normalized_subject == profile.case_id
        and selected_ref in {artifact_ref_identity_key(ref) for ref in claim.evidence_refs}
    }
    comparison = _project_claim(by_id.get(profile.comparison_claim_id))
    counter_claim = by_id.get(profile.counterexample_claim_id)
    comparison_profile = profile
    fresh_evaluation = selection.evaluated_ref if selection is not None else None
    if fresh_evaluation is not None:
        comparison_profile = replace(
            profile, rollout_store=cast("FileSystemCAS", store), counterexample_ref=fresh_evaluation
        )
    reversed_comparison = selection is not None and selection.scenario == "counterexample"
    rival_ref = (
        profile.rollout_ref if reversed_comparison else comparison_profile.counterexample_ref
    )
    has_rival_claim = counter_claim is not None and any(
        artifact_ref_identity_key(ref) == artifact_ref_identity_key(rival_ref)
        for ref in counter_claim.counterevidence_refs
    )
    rollout, counter_rollout = (
        _read_comparison_pair(comparison_profile)
        if has_rival_claim or reversed_comparison
        else (None, None)
    )
    if rollout is None:
        rollout = _read_rollout(profile, profile.rollout_ref)
    if reversed_comparison:
        rollout, counter_rollout = counter_rollout, rollout
    counterexample = _project_claim(counter_claim) if has_rival_claim and counter_rollout else None

    missing: list[Literal["rollout", "comparison_claim", "counterexample_claim"]] = []
    if rollout is None:
        missing.append("rollout")
    if comparison is None:
        missing.append("comparison_claim")
    if counterexample is None:
        missing.append("counterexample_claim")
    return RunDesignWorkspaceProjection(
        run_id=terminal.run_id,
        owner=profile.owner,
        case_id=profile.case_id,
        scope=profile.scope,
        status="missing" if len(missing) == 3 else "mixed" if missing else "complete",
        missing_inputs=tuple(missing),
        run_manifest_ref=terminal.manifest_ref,
        claim_ledger_ref=ledger_ref if comparison or counterexample else None,
        comparison_claim=comparison,
        counterexample_claim=counterexample,
        counterexample_candidate_strategy_id=(
            counter_rollout.selected_strategy_id if counterexample and counter_rollout else None
        ),
        rollout_ref=rollout.result_ref if rollout else None,
        incumbent_ref=rollout.incumbent_ref if rollout else None,
        capacity_ref=rollout.capacity_ref if rollout else None,
        outcome_id=rollout.request.profile.outcome_id if rollout else None,
        outcome_unit=rollout.request.profile.outcome_unit if rollout else None,
        currency=rollout.currency if rollout else None,
        candidate_strategy_id=rollout.selected_strategy_id if rollout else None,
        alternatives=tuple(_project_alternative(arm) for arm in rollout.arms) if rollout else (),
    )
