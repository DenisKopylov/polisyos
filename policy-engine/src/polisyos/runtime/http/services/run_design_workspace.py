"""Compose one selected local design workspace from its run and rollout owners."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from pydantic import BaseModel, ConfigDict

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ReadOnlyFileSystemCAS,
    SchemaInfo,
    artifact_ref_identity_key,
    validate_core_model_json_artifact,
)
from polisyos.core.security import get_current_access_scope_or_none
from polisyos.core.trace import RunTerminality
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.services.run_paper_case_record import RunBoundDesignRecordResolver
from polisyos.runtime.quality.rollout_evaluation import (
    RolloutEvaluationRead,
    RolloutEvaluationTrust,
    read_rollout_evaluation,
    read_rollout_revision_pair,
)
from polisyos.scientist.evidence.claims import (
    CLAIM_LEDGER_V2_KIND,
    CLAIM_LEDGER_V2_SCHEMA_NAME,
    CLAIM_LEDGER_V2_SCHEMA_VERSION,
    AppendOnlyClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
)
from polisyos.scientist.policy_design import PolicySlice

RUN_DESIGN_WORKSPACE_PROFILE_ENV = "POLISYOS_RUNTIME_DESIGN_WORKSPACE_PROFILE"

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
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

    def __post_init__(self) -> None:
        values = (
            self.owner,
            self.tenant_id,
            self.cell_id,
            self.run_id,
            self.case_id,
            self.comparison_claim_id,
            self.counterexample_claim_id,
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


class _Projection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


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
    )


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


def read_run_design_workspace(
    run: IndexedRunRecord,
    *,
    store: ArtifactStore,
    core_runs_root: Path,
    profiles: tuple[RunDesignWorkspaceProfile, ...],
) -> RunDesignWorkspaceProjection | None:
    """Read exact same-run claims and recompute the selected local rollout.

    Each of the three inputs contributes separately. An unresolved input stays
    missing; a claim's support or conflict stays visible independently of bundle
    completeness. Release authority is always held on this route.
    """
    scope = get_current_access_scope_or_none()
    if (
        not profiles
        or scope is None
        or run.source_kind != "core_run"
        or run.summary.run_terminality != RunTerminality.TERMINAL
        or not (scope.user_sub or scope.spiffe_id)
        or (scope.tenant_id, scope.cell_id) != (run.details.tenant_id, run.details.cell_id)
        or RuntimePermission.RUNS_REVIEW not in permissions_for_roles(scope.roles)
    ):
        return None
    selections = tuple(
        p
        for p in profiles
        if (p.run_id, p.tenant_id, p.cell_id)
        == (run.details.run_id, scope.tenant_id, scope.cell_id)
    )
    if len(selections) != 1:
        return None
    profile = selections[0]

    try:
        resolved = RunBoundDesignRecordResolver(store, core_runs_root).resolve(profile.run_id)
    except (LookupError, OSError, RuntimeError, TypeError, ValueError):
        return None
    terminal = resolved.terminal_source
    if (terminal.tenant_id, terminal.cell_id, resolved.binding.case_id) != (
        profile.tenant_id,
        profile.cell_id,
        profile.case_id,
    ):
        return None

    ledger_ref, claims = _read_ledger(store, tuple(terminal.manifest.outputs), terminal.run_id)
    selected_ref = artifact_ref_identity_key(profile.rollout_ref)
    by_id = {
        claim.claim_id: claim
        for claim in claims
        if claim.normalized_subject == profile.case_id
        and selected_ref in {artifact_ref_identity_key(ref) for ref in claim.evidence_refs}
    }
    comparison = _project_claim(by_id.get(profile.comparison_claim_id))
    counter_claim = by_id.get(profile.counterexample_claim_id)
    rollout = None
    counter_rollout = None
    if counter_claim and any(
        artifact_ref_identity_key(ref) == artifact_ref_identity_key(profile.counterexample_ref)
        for ref in counter_claim.counterevidence_refs
    ):
        rollout, counter_rollout = _read_comparison_pair(profile)
    counterexample = _project_claim(counter_claim) if counter_rollout else None
    if rollout is None:
        rollout = _read_rollout(profile, profile.rollout_ref)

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
