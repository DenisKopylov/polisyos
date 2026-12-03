"""Verify feedback without an operative write and govern a scoped simulated branch."""

from __future__ import annotations

import shutil
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    read_core_json_artifact_bytes,
)
from polisyos.core.canon import fingerprint
from polisyos.fabric import SimulationDB, file_lock, get_world_branch, resolve_world_snapshot
from polisyos.fabric.data_plane import (
    QuarantineRecord,
    list_quarantine_records,
    load_quarantine_record,
    persist_quarantine_record,
    reprocess_quarantine_records,
)
from polisyos.fabric.world import (
    create_world_branch,
    create_world_snapshot,
    update_world_branch_head,
)
from polisyos.foundry.methods.causal import NCMEngineMethod
from polisyos.ir import NCMSpecRef, load_ncm_spec_default_view
from polisyos.runtime.quality.confirmatory_feedback import (
    ConfirmatoryFeedbackTrust,
    read_confirmatory_feedback,
)
from polisyos.runtime.quality.world_model_record import (
    BranchMode,
    derive_candidate_scenario_world_model_record,
    load_world_model_record,
    persist_world_model_record,
    verify_staged_world_model_fabric_snapshot,
    verify_world_model_fabric_snapshot,
    world_model_artifact_views,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.fabric.world import (
        WorldBranchGovernanceEvidence,
        WorldBranchRecord,
        WorldSnapshotRecord,
    )
    from polisyos.ir import NCMSpec
    from polisyos.pdc import WorldModelRecord

_VERSION = "1.0"
_RULE = "world-learning/wp-hold-and-reviewed-scenario.v1"
_OWNER = ProducerInfo(component=__name__, version=_VERSION)
_HOLDS = ("WP-01", "WP-02")
_REFUSED = "refused"
_QUARANTINE_REASON = "observation_process_cannot_confirm_itself"
_Status = Literal["withheld_wp_hold", "quarantined", "refused", "scenario", "withdrawn"]
_Nonempty = Annotated[str, Field(min_length=1, max_length=512)]
_NodeValue = Annotated[int, Field(strict=True, ge=-(2**24), le=2**24)]


class WorldLearningError(ValueError):
    """The selected world, comparison, or lawful branch history could not be verified."""


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class WorldLearningContext(_Contract):
    """Exact policy, observed world, population, metric and evidence cutoff."""

    world_ref: ArtifactRef
    policy_ref: ArtifactRef
    population: _Nonempty
    metric_id: _Nonempty
    as_of: AwareDatetime


class WorldLearningAuthority(_Contract):
    """Configured independent Ed25519 authority for a local simulated-branch operation."""

    identity: _Nonempty
    public_key_pem: _Nonempty


class WorldLearningTrust(_Contract):
    """Runtime-selected context and separate authorities for review and withdrawal."""

    context: WorldLearningContext
    reviewer: WorldLearningAuthority
    withdrawal_authority: WorldLearningAuthority
    confirmatory: ConfirmatoryFeedbackTrust | None = None

    @model_validator(mode="after")
    def _independent_authorities(self) -> WorldLearningTrust:
        if (
            self.reviewer.identity == self.withdrawal_authority.identity
            or _key(self.reviewer)[1] == _key(self.withdrawal_authority)[1]
        ):
            raise ValueError("world_learning_independent_review_and_withdrawal_required")
        return self


class ScenarioWarrant(_Contract):
    """Authorize one exact structural simulation with a reversible simulated-branch effect."""

    KIND: ClassVar[str] = "runtime.world_learning_scenario_warrant"
    context: WorldLearningContext
    basis_model_ref: ArtifactRef
    proposal_model_ref: ArtifactRef
    factual_values: dict[_Nonempty, _NodeValue] = Field(min_length=1)
    interventions: dict[_Nonempty, _NodeValue] = Field(min_length=1)
    alternatives: tuple[_Nonempty, ...] = Field(min_length=1)
    next_independent_observation: _Nonempty
    observation_cost_minor_units: int = Field(ge=0)
    reviewed_at: AwareDatetime
    purpose: Literal["limited_scenario_structure"] = "limited_scenario_structure"
    rule: Literal["world-learning/wp-hold-and-reviewed-scenario.v1"] = _RULE


class ScenarioWithdrawal(_Contract):
    """Authorize reversal of only the retained scenario result and its current influence."""

    KIND: ClassVar[str] = "runtime.world_learning_scenario_withdrawal"
    context: WorldLearningContext
    scenario_result_ref: ArtifactRef
    reason: _Nonempty
    reviewed_at: AwareDatetime
    rule: Literal["world-learning/wp-hold-and-reviewed-scenario.v1"] = _RULE


class _Effect(_Contract):
    kind: Literal["effect"]
    source_ref: ArtifactRef | None = None


class _Scenario(_Contract):
    kind: Literal["scenario"]
    source_ref: ArtifactRef


class _Withdrawal(_Contract):
    kind: Literal["withdraw"]
    source_ref: ArtifactRef


class _Reprocess(_Contract):
    kind: Literal["reprocess"]
    source_ref: ArtifactRef


class WorldLearningRequest(_Contract):
    """Select one effect review, scenario warrant, withdrawal, or quarantine replay."""

    context: WorldLearningContext
    operation: Annotated[
        _Effect | _Scenario | _Withdrawal | _Reprocess, Field(discriminator="kind")
    ]


class ScenarioComparison(_Contract):
    """Exact native comparison of the same query in the observed basis and candidate model."""

    engine: _Nonempty
    metric_id: _Nonempty
    basis: _Nonempty
    candidate: _Nonempty


class _Permit(_Contract):
    KIND: ClassVar[str] = "runtime.world_learning_branch_permit"
    request: WorldLearningRequest
    branch: _Nonempty
    previous_snapshot: _Nonempty
    target_snapshot: _Nonempty
    previous_revision: int = Field(ge=1)
    comparison: ScenarioComparison | None = None


class _Receipt(_Contract):
    KIND: ClassVar[str] = "runtime.world_learning_result"
    request: WorldLearningRequest
    status: _Status
    reason: _Nonempty
    observed_snapshot: _Nonempty
    observed_revision: int = Field(ge=1)
    permit_ref: ArtifactRef | None = None
    world_ref: ArtifactRef | None = None
    quarantine_ref: ArtifactRef | None = None
    branch: _Nonempty | None = None
    branch_head_revision: int | None = Field(default=None, ge=1)
    comparison: ScenarioComparison | None = None
    reprocess_attempted: int = Field(default=0, ge=0)
    rule: Literal["world-learning/wp-hold-and-reviewed-scenario.v1"] = _RULE


class WorldLearningRead(_Receipt):
    """Auditable result and live influence from native branch history."""

    result_ref: ArtifactRef
    current_influence: Literal["none", "candidate_scenario", "withdrawn"]
    current_simulation_world_ref: ArtifactRef | None = None
    current_simulated_value: str | None = None
    operative_world_mutated: Literal[False] = False
    posterior: Literal["withheld"] = "withheld"
    wp_holds: tuple[Literal["WP-01"], Literal["WP-02"]] = _HOLDS


def _key(authority: WorldLearningAuthority) -> tuple[Ed25519Verifier, str]:
    verifier = Ed25519Verifier(strict_identity=True)
    return verifier, verifier.load_trusted_key_pem(
        authority.public_key_pem.encode(), identity=authority.identity
    )


def _link(ref: ArtifactRef, role: str) -> InputRef:
    if ref.manifest_profile_sha256 is None:
        raise WorldLearningError("world_learning_exact_artifact_profile_required")
    return input_ref_from_artifact_ref(ref, role=role)


def _context_inputs(context: WorldLearningContext) -> list[InputRef]:
    return [
        _link(context.world_ref, "selected_world"),
        _link(context.policy_ref, "selected_policy"),
    ]


def _request_inputs(request: WorldLearningRequest) -> list[InputRef]:
    inputs = _context_inputs(request.context)
    if request.operation.source_ref is not None:
        inputs.append(_link(request.operation.source_ref, "selected_source"))
    return inputs


def _warrant_inputs(warrant: ScenarioWarrant) -> list[InputRef]:
    return [
        *_context_inputs(warrant.context),
        _link(warrant.basis_model_ref, "basis_model"),
        _link(warrant.proposal_model_ref, "candidate_model"),
    ]


def _put(store: FileSystemCAS, kind: str, value: BaseModel, inputs: list[InputRef]) -> ArtifactRef:
    return store.put_json(
        value.model_dump(mode="json", exclude_none=True),
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version=_VERSION),
            producer=_OWNER,
            inputs=inputs,
        ),
        return_selected_profile=True,
    )


def _get[M: BaseModel](store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[M]) -> M:
    _link(ref, "selected")
    manifest = store.get_manifest(ref)
    if (
        ref.kind != kind
        or manifest.producer != _OWNER
        or manifest.artifact_schema != SchemaInfo(name=kind, version=_VERSION)
    ):
        raise WorldLearningError("world_learning_artifact_owner_mismatch")
    return model.model_validate_json(read_core_json_artifact_bytes(store, ref))


def _verify_inputs(store: FileSystemCAS, ref: ArtifactRef, inputs: list[InputRef]) -> None:
    if list(store.get_manifest(ref).inputs) != inputs:
        raise WorldLearningError("world_learning_artifact_lineage_mismatch")


def _verify_signer(
    store: FileSystemCAS, ref: ArtifactRef, authority: WorldLearningAuthority
) -> None:
    verifier, key_id = _key(authority)
    result = store.verify_signature(ref, verifier)
    if not result.ok or result.key_id != key_id or result.signer_identity != authority.identity:
        raise WorldLearningError("world_learning_detached_authority_failed")


def persist_scenario_warrant(store: FileSystemCAS, warrant: ScenarioWarrant) -> ArtifactRef:
    """Prepare an exact scope and comparison for the configured reviewer to sign."""
    return _put(store, ScenarioWarrant.KIND, warrant, _warrant_inputs(warrant))


def _withdrawal_inputs(value: ScenarioWithdrawal) -> list[InputRef]:
    return [
        *_context_inputs(value.context),
        _link(value.scenario_result_ref, "scenario_being_withdrawn"),
    ]


def persist_scenario_withdrawal(store: FileSystemCAS, value: ScenarioWithdrawal) -> ArtifactRef:
    """Prepare an exact withdrawal artifact for the configured authority to sign."""
    return _put(store, ScenarioWithdrawal.KIND, value, _withdrawal_inputs(value))


def _locator(ref: ArtifactRef) -> str:
    _link(ref, "event")
    return f"{ref.artifact_id}@{ref.manifest_profile_sha256}"


def _root(world: WorldModelRecord) -> Path:
    return Path(world.fabric_world_ref.snapshot_root)


def _observed(
    store: FileSystemCAS, trust: WorldLearningTrust
) -> tuple[WorldModelRecord, WorldBranchRecord]:
    _context_inputs(trust.context)
    read_core_json_artifact_bytes(store, trust.context.policy_ref)
    world = load_world_model_record(store, trust.context.world_ref)
    if (
        world.branch_mode != BranchMode.OBSERVED
        or world.population_scope != trust.context.population
    ):
        raise WorldLearningError("world_learning_trusted_world_scope_mismatch")
    branch = get_world_branch(_root(world), world.fabric_world_ref.branch)
    if branch.branch_kind != "observed" or branch.deleted_at is not None:
        raise WorldLearningError("world_learning_trusted_observed_branch_missing")
    return world, branch


def _receipt_inputs(receipt: _Receipt) -> list[InputRef]:
    inputs = _request_inputs(receipt.request)
    for ref, role in (
        (receipt.permit_ref, "verified_branch_permit"),
        (receipt.world_ref, "versioned_scenario_world"),
        (receipt.quarantine_ref, "quarantine_record"),
    ):
        if ref is not None:
            inputs.append(_link(ref, role))
    return inputs


def _result(store: FileSystemCAS, receipt: _Receipt) -> ArtifactRef:
    return _put(store, receipt.KIND, receipt, _receipt_inputs(receipt))


def _receipt(
    request: WorldLearningRequest, observed: WorldBranchRecord, status: _Status, reason: str
) -> _Receipt:
    return _Receipt(
        request=request,
        status=status,
        reason=reason,
        observed_snapshot=observed.head_snapshot_id,
        observed_revision=observed.head_revision,
    )


def _effect(
    store: FileSystemCAS, request: WorldLearningRequest, trust: WorldLearningTrust
) -> tuple[_Status, str]:
    operation = request.operation
    if not isinstance(operation, _Effect) or operation.source_ref is None:
        return _REFUSED, "effect_source_missing"
    if trust.confirmatory is None:
        return _REFUSED, "confirmatory_authority_unavailable"
    try:
        source = read_confirmatory_feedback(store, operation.source_ref, trust=trust.confirmatory)
    except (ValueError, KeyError, FileNotFoundError):
        return _REFUSED, "source_is_not_verified_confirmatory_feedback"
    expected = request.context
    if (
        source.request.world_ref != expected.world_ref
        or source.policy_ref != expected.policy_ref
        or source.population != expected.population
        or source.metric_id != expected.metric_id
        or source.as_of != expected.as_of
    ):
        return _REFUSED, "confirmatory_feedback_scope_mismatch"
    if source.classification == "measurement_change" or "measurement_change" in source.contributors:
        return "quarantined", _QUARANTINE_REASON
    if source.classification != "prediction_error" or source.world_mutated:
        return _REFUSED, "confirmatory_feedback_does_not_support_effect"
    return "withheld_wp_hold", "operative_confirmation_withheld_by_wp01_wp02"


def _quarantine(store: FileSystemCAS, request: WorldLearningRequest) -> ArtifactRef:
    record_id = f"world-learning.{fingerprint(request.model_dump(mode='json'))}"
    for artifact_id, record in list_quarantine_records(store, source=__name__):
        if record.record_id == record_id:
            manifest = store.get_manifest(artifact_id)
            ref = ArtifactRef(
                artifact_id=artifact_id,
                kind=manifest.kind,
                media_type=manifest.media_type,
                manifest_profile_sha256=artifact_manifest_profile_sha256(manifest),
            )
            _verify_quarantine(store, ref, request)
            return ref
    return persist_quarantine_record(
        store,
        record=QuarantineRecord(
            record_id=record_id,
            created_at=request.context.as_of.isoformat(),
            reason=_QUARANTINE_REASON,
            severity="blocked",
            source=__name__,
            schema_version=_VERSION,
            downstream_impacts=("operative_posterior", "observed_world_head"),
            context={"world_learning_request": request.model_dump(mode="json")},
        ),
        selected_inputs=_request_inputs(request),
    )


def _verify_quarantine(
    store: FileSystemCAS, ref: ArtifactRef, source: WorldLearningRequest
) -> QuarantineRecord:
    record = load_quarantine_record(store, str(ref.artifact_id))
    if (
        ref.kind != "fabric.quarantine_record"
        or record.source != __name__
        or record.reason != _QUARANTINE_REASON
        or record.context != {"world_learning_request": source.model_dump(mode="json")}
    ):
        raise WorldLearningError("world_learning_quarantine_source_mismatch")
    _verify_inputs(store, ref, _request_inputs(source))
    return record


def _keep_quarantined(_payload: object, _record: QuarantineRecord) -> object:
    raise WorldLearningError(_QUARANTINE_REASON)


def _warrant(
    store: FileSystemCAS, request: WorldLearningRequest, trust: WorldLearningTrust
) -> ScenarioWarrant:
    operation = request.operation
    if not isinstance(operation, _Scenario):
        raise WorldLearningError("world_learning_expected_scenario_request")
    warrant = _get(store, operation.source_ref, ScenarioWarrant.KIND, ScenarioWarrant)
    _verify_signer(store, operation.source_ref, trust.reviewer)
    _verify_inputs(store, operation.source_ref, _warrant_inputs(warrant))
    if warrant.context != request.context or warrant.reviewed_at < request.context.as_of:
        raise WorldLearningError("scenario_warrant_scope_or_review_time_mismatch")
    return warrant


def _simulate(model: NCMSpec, warrant: ScenarioWarrant) -> str:
    intervention = {key: float(value) for key, value in warrant.interventions.items()}
    result = NCMEngineMethod.pure_step(
        {
            "ncm_query_data": {
                "ncm_spec": model,
                "evidence": {key: float(value) for key, value in warrant.factual_values.items()},
                "interventions": [intervention],
                "query_vars": [warrant.context.metric_id],
                "n_samples": 1,
            }
        },
        {"__seed__": 0},
    )["counterfactual_result"]
    (world,) = result["world_summaries"]
    outcome = world[warrant.context.metric_id]
    value = outcome["mean"]
    if (
        result["n_worlds"] != 1
        or result["n_samples"] != 1
        or result["warnings"]
        or world["intervention"] != intervention
        or outcome["n_samples"] != 1
        or not isfinite(value)
    ):
        raise WorldLearningError("scenario_query_did_not_produce_one_finite_native_outcome")
    return str(value)


def _compare(
    store: FileSystemCAS, base: WorldModelRecord, warrant: ScenarioWarrant
) -> ScenarioComparison:
    if warrant.basis_model_ref not in world_model_artifact_views(base).ncm_refs:
        raise WorldLearningError("scenario_baseline_ncm_not_bound_to_exact_world")
    ir_store = ensure_ir_artifact_store(store)
    model_refs = (warrant.basis_model_ref, warrant.proposal_model_ref)
    basis, proposal = (
        load_ncm_spec_default_view(ir_store, NCMSpecRef.model_validate(ref.model_dump()))
        for ref in model_refs
    )
    target = warrant.context.metric_id
    variables = set(basis.endogenous_vars)
    old_eq = {equation.variable: equation for equation in basis.structural_equations}
    new_eq = {equation.variable: equation for equation in proposal.structural_equations}
    if (
        variables != set(proposal.endogenous_vars)
        or basis.exogenous_specs != proposal.exogenous_specs
        or set(old_eq) != variables
        or set(new_eq) != variables
        or target not in variables
        or {key for key in variables if old_eq[key] != new_eq[key]} != {target}
        or set(warrant.factual_values) != variables
        or not set(warrant.interventions) <= variables - {target}
    ):
        raise WorldLearningError("scenario_scope_requires_one_selected_structural_equation_edit")
    original = _simulate(basis, warrant)
    candidate = _simulate(proposal, warrant)
    if float(original) == float(candidate):
        raise WorldLearningError("scenario_proposed_edit_has_no_scoped_simulated_effect")
    return ScenarioComparison(
        engine=NCMEngineMethod.signature.fqn,
        metric_id=target,
        basis=original,
        candidate=candidate,
    )


def _exact_event(
    branch: WorldBranchRecord, permit: _Permit, locator: str, actor: str
) -> WorldBranchGovernanceEvidence | None:
    kind = (
        "branch_head_updated"
        if isinstance(permit.request.operation, _Scenario)
        else "branch_head_rolled_back"
    )
    events = [
        event
        for event in branch.governance_events
        if event.retained_audit_ref == locator and event.event_kind == kind
    ]
    if not events:
        return None
    (event,) = events
    if (
        event.actor != actor
        or event.target_branch != permit.branch
        or event.source_snapshot_id != permit.previous_snapshot
        or event.target_snapshot_id != permit.target_snapshot
        or event.metadata.get("previous_head_revision") != permit.previous_revision
        or event.metadata.get("head_revision") != permit.previous_revision + 1
    ):
        raise WorldLearningError("scenario_branch_event_does_not_match_verified_permit")
    return event


def _admit(
    store: FileSystemCAS,
    world: WorldModelRecord,
    observed: WorldBranchRecord,
    permit: _Permit,
    actor: str,
) -> tuple[ArtifactRef, WorldBranchGovernanceEvidence]:
    root = _root(world)
    inputs = _request_inputs(permit.request)
    ref = _put(store, permit.KIND, permit, inputs)
    locator = _locator(ref)
    branch = get_world_branch(root, permit.branch)
    event = _exact_event(branch, permit, locator, actor)
    if event is None:

        def verify(
            current: WorldBranchRecord, target: WorldSnapshotRecord, selected_actor: str
        ) -> str | None:
            stored = _get(store, ref, permit.KIND, _Permit)
            _verify_inputs(store, ref, inputs)
            protected = get_world_branch(root, observed.branch_name)
            if (
                stored != permit
                or current.branch_kind != "scenario"
                or current.observed_state != "simulated"
                or not current.verified_head_required
                or selected_actor != actor
                or target.snapshot_id != permit.target_snapshot
                or protected.head_snapshot_id != observed.head_snapshot_id
                or protected.head_revision != observed.head_revision
            ):
                return None
            verify_staged_world_model_fabric_snapshot(world, target.snapshot_id)
            return locator

        branch = update_world_branch_head(
            root,
            branch_name=permit.branch,
            head_snapshot_id=permit.target_snapshot,
            actor=actor,
            reason=permit.request.operation.kind,
            expected_head_revision=permit.previous_revision,
            expected_head_snapshot_id=permit.previous_snapshot,
            verify_head=verify,
        )
        event = _exact_event(branch, permit, locator, actor)
    if event is None:
        raise WorldLearningError("scenario_branch_effect_missing")
    return ref, event


def _stage(
    world: WorldModelRecord,
    request: WorldLearningRequest,
    warrant: ScenarioWarrant,
    actor: str,
) -> tuple[WorldBranchRecord, str]:
    operation = request.operation
    if not isinstance(operation, _Scenario):
        raise WorldLearningError("world_learning_expected_scenario_request")
    marker = _locator(operation.source_ref)
    root = _root(world)
    base_snapshot_id = world.fabric_world_ref.snapshot_id
    branch_name = f"learning-scenario-{fingerprint(marker)[:24]}"
    target_id = f"{branch_name}-snapshot"
    provenance = {"warrant": marker, "observed_world": _locator(request.context.world_ref)}
    try:
        branch = get_world_branch(root, branch_name)
    except FileNotFoundError:
        branch = create_world_branch(
            root,
            branch_name=branch_name,
            base_snapshot_id=base_snapshot_id,
            provenance=provenance,
            actor=actor,
            reason="reviewed_candidate_structure",
            retained_audit_ref=marker,
            branch_kind="scenario",
            scenario_ref=marker,
            assumption_lineage_refs=(marker,),
            model_lineage_refs=(_locator(warrant.proposal_model_ref),),
            valid_from=world.fabric_world_ref.as_of_valid_time,
            verified_head_required=True,
        )
    if (
        not branch.verified_head_required
        or branch.branch_kind != "scenario"
        or branch.scenario_ref != marker
        or branch.base_snapshot_id != base_snapshot_id
        or any(branch.provenance.get(k) != v for k, v in provenance.items())
    ):
        raise WorldLearningError("scenario_branch_owner_or_base_mismatch")
    try:
        staged = resolve_world_snapshot(root, snapshot_id=target_id)
    except FileNotFoundError:
        source = resolve_world_snapshot(root, snapshot_id=base_snapshot_id)
        governance = source.governance
        encryption = governance.encryption if governance is not None else None
        with TemporaryDirectory(prefix=".stage-learning-", dir=root) as working:
            temporary_db = Path(working) / "source.duckdb"
            shutil.copyfile(source.snapshot_path, temporary_db)
            with SimulationDB(db_path=str(temporary_db)) as db:
                staged = create_world_snapshot(
                    db,
                    snapshot_root=root,
                    snapshot_id=target_id,
                    branch_name=branch_name,
                    base_snapshot_id=base_snapshot_id,
                    as_of_tx_time=source.as_of_tx_time,
                    as_of_valid_time=source.as_of_valid_time,
                    provenance=provenance,
                    tags=source.tags,
                    classification=governance.classification if governance else None,
                    column_classification=governance.column_classification if governance else None,
                    encrypted_at_rest=bool(
                        encryption and encryption.mode == "envelope" and encryption.verified
                    ),
                    field_level_encrypted=bool(
                        encryption and encryption.mode == "field_level" and encryption.verified
                    ),
                    encryption_key_reference=encryption.key_reference if encryption else None,
                    advance_branch=False,
                )
    if (
        staged.branch_name != branch_name
        or staged.base_snapshot_id != base_snapshot_id
        or staged.provenance != provenance
    ):
        raise WorldLearningError("scenario_staged_snapshot_provenance_mismatch")
    return branch, target_id


def _derive(
    base: WorldModelRecord,
    request: WorldLearningRequest,
    permit: _Permit,
    warrant: ScenarioWarrant,
    event: WorldBranchGovernanceEvidence,
) -> WorldModelRecord:
    operation = request.operation
    if not isinstance(operation, _Scenario):
        raise WorldLearningError("world_learning_expected_scenario_request")
    record = derive_candidate_scenario_world_model_record(
        base,
        ncm_artifact_ref=warrant.proposal_model_ref,
        declaration_content_hash=str(operation.source_ref.artifact_id),
        scenario_fabric_ref=base.fabric_world_ref.model_copy(
            update={
                "branch": permit.branch,
                "snapshot_id": permit.target_snapshot,
                "as_of_tx_time": event.created_at,
            }
        ),
    )
    verify_world_model_fabric_snapshot(record)
    return record


def _scenario(
    store: FileSystemCAS,
    request: WorldLearningRequest,
    trust: WorldLearningTrust,
    world: WorldModelRecord,
    observed: WorldBranchRecord,
) -> _Receipt:
    try:
        warrant = _warrant(store, request, trust)
        comparison = _compare(store, world, warrant)
        if world.authority_status != "limited":
            raise WorldLearningError("scenario_requires_a_limited_world_basis")
        verify_world_model_fabric_snapshot(world)
    except (ValueError, KeyError, FileNotFoundError):
        return _receipt(request, observed, _REFUSED, "scenario_structure_or_authority_rejected")
    branch, target = _stage(world, request, warrant, trust.reviewer.identity)
    permit = _Permit(
        request=request,
        branch=branch.branch_name,
        previous_snapshot=branch.base_snapshot_id,
        target_snapshot=target,
        previous_revision=1,
        comparison=comparison,
    )
    permit_ref, event = _admit(store, world, observed, permit, trust.reviewer.identity)
    record = _derive(world, request, permit, warrant, event)
    world_ref = persist_world_model_record(store, record, return_selected_profile=True)
    return _receipt(
        request, observed, "scenario", "reviewed_limited_structural_scenario"
    ).model_copy(
        update={
            "permit_ref": permit_ref,
            "world_ref": world_ref,
            "branch": permit.branch,
            "branch_head_revision": permit.previous_revision + 1,
            "comparison": comparison,
        }
    )


def _load_receipt(store: FileSystemCAS, ref: ArtifactRef) -> _Receipt:
    receipt = _get(store, ref, _Receipt.KIND, _Receipt)
    _verify_inputs(store, ref, _receipt_inputs(receipt))
    return receipt


def _withdrawal(
    store: FileSystemCAS, request: WorldLearningRequest, trust: WorldLearningTrust
) -> tuple[ScenarioWithdrawal, _Receipt]:
    operation = request.operation
    if not isinstance(operation, _Withdrawal):
        raise WorldLearningError("world_learning_expected_withdrawal_request")
    source = _get(store, operation.source_ref, ScenarioWithdrawal.KIND, ScenarioWithdrawal)
    _verify_signer(store, operation.source_ref, trust.withdrawal_authority)
    _verify_inputs(store, operation.source_ref, _withdrawal_inputs(source))
    original = _load_receipt(store, source.scenario_result_ref)
    if (
        source.context != request.context
        or original.request.context != request.context
        or original.status != "scenario"
        or source.reviewed_at < original.request.context.as_of
    ):
        raise WorldLearningError("scenario_withdrawal_scope_mismatch")
    return source, original


def _withdraw(
    store: FileSystemCAS,
    request: WorldLearningRequest,
    trust: WorldLearningTrust,
    world: WorldModelRecord,
    observed: WorldBranchRecord,
) -> _Receipt:
    try:
        source, original = _withdrawal(store, request, trust)
        prior = read_world_learning(store, source.scenario_result_ref, trust=trust)
        if original.permit_ref is None or prior.current_influence == "none":
            raise WorldLearningError("scenario_withdrawal_original_governed_effect_missing")
        first = _get(store, original.permit_ref, _Permit.KIND, _Permit)
        permit = _Permit(
            request=request,
            branch=first.branch,
            previous_snapshot=first.target_snapshot,
            target_snapshot=first.previous_snapshot,
            previous_revision=first.previous_revision + 1,
        )
        branch = get_world_branch(_root(world), permit.branch)
        earlier = [
            event
            for event in branch.governance_events
            if event.event_kind == "branch_head_rolled_back"
        ]
        if earlier:
            candidate = _put(store, permit.KIND, permit, _request_inputs(request))
            if (
                _exact_event(
                    branch, permit, _locator(candidate), trust.withdrawal_authority.identity
                )
                is None
            ):
                raise WorldLearningError("scenario_already_withdrawn_by_other_review")
    except (ValueError, KeyError, FileNotFoundError):
        return _receipt(request, observed, _REFUSED, "scenario_withdrawal_not_authorized")
    permit_ref, _ = _admit(store, world, observed, permit, trust.withdrawal_authority.identity)
    return _receipt(
        request, observed, "withdrawn", "scope_restored_to_retained_observed_basis"
    ).model_copy(
        update={
            "permit_ref": permit_ref,
            "world_ref": request.context.world_ref,
            "branch": permit.branch,
            "branch_head_revision": permit.previous_revision + 1,
        }
    )


def _reprocess(
    store: FileSystemCAS,
    request: WorldLearningRequest,
    observed: WorldBranchRecord,
    trust: WorldLearningTrust,
) -> _Receipt:
    operation = request.operation
    if not isinstance(operation, _Reprocess):
        raise WorldLearningError("world_learning_expected_reprocess_request")
    try:
        original = read_world_learning(store, operation.source_ref, trust=trust)
        if (
            original.quarantine_ref is None
            or original.status != "quarantined"
            or not isinstance(original.request.operation, _Effect)
            or original.request.context != request.context
        ):
            raise WorldLearningError("world_learning_reprocess_not_original_quarantine")
        prior = _verify_quarantine(store, original.quarantine_ref, original.request)
    except (ValueError, KeyError, FileNotFoundError):
        return _receipt(request, observed, _REFUSED, "reprocess_refused_without_exact_quarantine")
    outcome = reprocess_quarantine_records(
        store,
        artifact_ids=(str(original.quarantine_ref.artifact_id),),
        source=__name__,
        handler=_keep_quarantined,
    )
    if (
        outcome.attempted != 1
        or outcome.succeeded != 0
        or outcome.failed_record_ids != (prior.record_id,)
    ):
        raise WorldLearningError("quarantined_replay_was_not_isolated")
    return _receipt(request, observed, "quarantined", _QUARANTINE_REASON).model_copy(
        update={"quarantine_ref": original.quarantine_ref, "reprocess_attempted": outcome.attempted}
    )


def execute_world_learning(
    store: FileSystemCAS, request: WorldLearningRequest, *, trust: WorldLearningTrust
) -> ArtifactRef:
    """Run one externally readable learning review under the protected observed scope."""
    world, initial = _observed(store, trust)
    with file_lock(_root(world) / "world-learning" / ".review.lock"):
        observed = get_world_branch(_root(world), initial.branch_name)
        if request.context != trust.context:
            result = _receipt(request, observed, _REFUSED, "learning_exact_context_mismatch")
        elif observed.head_snapshot_id != world.fabric_world_ref.snapshot_id:
            result = _receipt(request, observed, _REFUSED, "observed_world_is_no_longer_current")
        elif isinstance(request.operation, _Scenario):
            result = _scenario(store, request, trust, world, observed)
        elif isinstance(request.operation, _Withdrawal):
            result = _withdraw(store, request, trust, world, observed)
        elif isinstance(request.operation, _Reprocess):
            result = _reprocess(store, request, observed, trust)
        else:
            status, reason = _effect(store, request, trust)
            quarantine = _quarantine(store, request) if status == "quarantined" else None
            result = _receipt(request, observed, status, reason).model_copy(
                update={"quarantine_ref": quarantine}
            )
        return _result(store, result)


def _reopen_branch(
    store: FileSystemCAS, world: WorldModelRecord, receipt: _Receipt, trust: WorldLearningTrust
) -> tuple[Literal["candidate_scenario", "withdrawn"], ScenarioComparison]:
    ref = receipt.permit_ref
    if ref is None or receipt.world_ref is None:
        raise WorldLearningError("scenario_committed_permit_or_world_missing")
    permit = _get(store, ref, _Permit.KIND, _Permit)
    _verify_inputs(store, ref, _request_inputs(permit.request))
    if (
        permit.request != receipt.request
        or permit.branch != receipt.branch
        or receipt.branch_head_revision != permit.previous_revision + 1
        or permit.comparison != receipt.comparison
    ):
        raise WorldLearningError("scenario_receipt_does_not_match_permit")
    branch = get_world_branch(_root(world), permit.branch)
    is_scenario = receipt.status == "scenario"
    actor = trust.reviewer.identity if is_scenario else trust.withdrawal_authority.identity
    event = _exact_event(branch, permit, _locator(ref), actor)
    if event is None:
        raise WorldLearningError("scenario_branch_governance_event_missing")
    if is_scenario:
        warrant = _warrant(store, receipt.request, trust)
        expected = _derive(world, receipt.request, permit, warrant, event)
        retained = load_world_model_record(store, receipt.world_ref)
        comparison = _compare(store, world, warrant)
        if expected != retained or comparison != receipt.comparison:
            raise WorldLearningError("scenario_historical_recomputation_mismatch")
        if branch.head_snapshot_id == permit.target_snapshot:
            return "candidate_scenario", comparison
        rolled_back = any(
            row.event_kind == "branch_head_rolled_back"
            and row.source_snapshot_id == permit.target_snapshot
            and row.target_snapshot_id == branch.base_snapshot_id
            for row in branch.governance_events
        )
        if not rolled_back or branch.head_snapshot_id != branch.base_snapshot_id:
            raise WorldLearningError("scenario_unexplained_influence_change")
    else:
        _, prior = _withdrawal(store, receipt.request, trust)
        if (
            prior.branch != branch.branch_name
            or receipt.world_ref != receipt.request.context.world_ref
            or branch.head_snapshot_id != permit.target_snapshot
            or permit.target_snapshot != world.fabric_world_ref.snapshot_id
        ):
            raise WorldLearningError("scenario_withdrawal_failed_to_restore_original_scope")
        previous_influence, comparison = _reopen_branch(store, world, prior, trust)
        if previous_influence != "withdrawn":
            raise WorldLearningError("scenario_withdrawal_original_influence_still_active")
    return "withdrawn", comparison


def read_world_learning(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: WorldLearningTrust
) -> WorldLearningRead:
    """Consume an exact review and independently replay its scoped history and current influence."""
    receipt = _load_receipt(store, ref)
    world, _ = _observed(store, trust)
    influence: Literal["none", "candidate_scenario", "withdrawn"] = "none"
    current_world = None
    current_value = None
    if receipt.status != _REFUSED and receipt.request.context != trust.context:
        raise WorldLearningError("world_learning_read_context_mismatch")
    if receipt.status in ("scenario", "withdrawn"):
        influence, comparison = _reopen_branch(store, world, receipt, trust)
        if influence == "candidate_scenario":
            current_world, current_value = receipt.world_ref, comparison.candidate
        else:
            current_world, current_value = receipt.request.context.world_ref, comparison.basis
    elif receipt.status in ("quarantined", "withheld_wp_hold"):
        source_request = receipt.request
        if isinstance(receipt.request.operation, _Reprocess):
            previous = _load_receipt(store, receipt.request.operation.source_ref)
            if (
                previous.status != "quarantined"
                or previous.quarantine_ref != receipt.quarantine_ref
                or receipt.reprocess_attempted != 1
            ):
                raise WorldLearningError("quarantined_reprocess_receipt_mismatch")
            source_request = previous.request
        if _effect(store, source_request, trust) != (receipt.status, receipt.reason):
            raise WorldLearningError("world_learning_confirmatory_replay_mismatch")
        if receipt.status == "quarantined":
            if receipt.quarantine_ref is None:
                raise WorldLearningError("world_learning_quarantine_record_missing")
            _verify_quarantine(store, receipt.quarantine_ref, source_request)
    return WorldLearningRead(
        **receipt.model_dump(mode="python"),
        result_ref=ref,
        current_influence=influence,
        current_simulation_world_ref=current_world,
        current_simulated_value=current_value,
    )
