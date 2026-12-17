"""Reconcile decision readers against changes in verified institutional facts."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Annotated, Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.artifacts.backends.config import ArtifactStoreConfig, build_artifact_store
from polisyos.core.security import tenant_scope
from polisyos.scientist import DecisionValidityService
from polisyos.scientist.evidence.claims import AppendOnlyClaimLedger
from polisyos.scientist.governance.continuous import (
    DecisionValidityStatus,
    GovernanceMonitorEvent,
    LegalChangePerturbation,
    build_partial_scope_reissue_packet,
    build_reissue_packet,
    load_reissue_packet,
    persist_governance_monitor_event,
    persist_reissue_packet,
    resolve_governance_monitor_event,
)

from .epoch_validity_cascade import (
    AdvisoryPerturbationEvent,
    EpochDependencyEdge,
    EpochDependencyGraph,
    TargetDispositionVector,
    _semantic_hash,
    resolve_owner_target_dispositions,
)
from .institutional_event_intake import (
    InstitutionalAct,
    InstitutionalEventIntakeRead,
    InstitutionalEventScope,
    InstitutionalEventTrust,
    read_institutional_event_intake,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from polisyos.core.artifacts import InputRef

_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_KIND_PREFIX = "runtime.quality.decision_basis"
_PURPOSE = "decision_basis_revalidation"
_REASON = "Verified change to an institutional fact in the selected decision basis."
_Text = Annotated[str, Field(min_length=1, pattern=r"^\S(?:.*\S)?$")]
_Edges = "Iterable[tuple[str, ArtifactRef]]"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DecisionBasisSelector(_Model):
    """One record, enumerated set, or live provision query at a named source."""

    kind: Literal["record", "set", "query"]
    source_id: _Text
    provision_id: _Text
    norm_ids: tuple[_Text, ...] = ()

    @model_validator(mode="after")
    def _require_exact_selector(self) -> Self:
        if len(self.norm_ids) != len(set(self.norm_ids)):
            raise ValueError("decision_basis_repeated_norm")
        if (
            (self.kind == "record" and len(self.norm_ids) != 1)
            or (self.kind == "set" and not self.norm_ids)
            or (self.kind == "query" and self.norm_ids)
        ):
            raise ValueError("decision_basis_invalid_selector")
        return self


class DecisionBasisClaim(_Model):
    """Institutional footprint of one exact claim in the original ledger."""

    claim_id: _Text
    selectors: tuple[DecisionBasisSelector, ...] = ()

    @model_validator(mode="after")
    def _require_unique_selectors(self) -> Self:
        if len(self.selectors) != len(set(self.selectors)):
            raise ValueError("decision_basis_repeated_claim_selector")
        return self


class DecisionBasisRegistration(_Model):
    """Scope and complete claim denominator prepared for a detached owner signature."""

    scope: InstitutionalEventScope
    baseline_intake_ref: ArtifactRef
    original_packet_ref: ArtifactRef
    original_claim_ledger_ref: ArtifactRef
    claims: tuple[DecisionBasisClaim, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _require_unique_claims(self) -> Self:
        if len({claim.claim_id for claim in self.claims}) != len(self.claims):
            raise ValueError("decision_basis_repeated_claim")
        return self


class DecisionBasisRevalidation(_Model):
    """Owner attestation binding one evaluated successor to an exact reviewed basis."""

    registration_ref: ArtifactRef
    current_intake_ref: ArtifactRef
    successor_packet_ref: ArtifactRef
    affected_claim_ids: tuple[_Text, ...] = Field(min_length=1)


class DecisionBasisReissueTrust(_Model):
    """Pinned intake trust and decision-basis owner for the selected local subject."""

    event_trust: InstitutionalEventTrust
    owner_id: _Text
    owner_public_key_pem: str = Field(min_length=1)


class DecisionBasisReissueRequest(_Model):
    """Compare known cuts, with an optional owner-attested native successor."""

    registration_ref: ArtifactRef
    original_packet_ref: ArtifactRef
    previous_intake_ref: ArtifactRef
    current_intake_ref: ArtifactRef
    successor_packet_ref: ArtifactRef | None = None
    revalidation_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def _require_revalidation_for_successor(self) -> Self:
        if (self.successor_packet_ref is None) != (self.revalidation_ref is None):
            raise ValueError("decision_basis_successor_requires_owner_revalidation")
        return self


class _SelectorSnapshot(_Model):
    selector: DecisionBasisSelector
    member_refs: tuple[ArtifactRef, ...]


class _SelectorDelta(_Model):
    before_ref: ArtifactRef
    selector: DecisionBasisSelector
    removed_member_refs: tuple[ArtifactRef, ...]
    added_member_refs: tuple[ArtifactRef, ...]


class _SelectorBinding(_Model):
    before_ref: ArtifactRef
    delta_ref: ArtifactRef | None


class _ClaimBinding(_Model):
    claim_id: str
    target_ref: ArtifactRef


class _PublicChange(_Model):
    claim_ids: tuple[str, ...]
    status: Literal["review_required", "reissued"]
    reason: str


class _Revision(_Model):
    request: DecisionBasisReissueRequest
    dependency_graph: EpochDependencyGraph
    dispositions: TargetDispositionVector
    selectors: tuple[_SelectorBinding, ...]
    claims: tuple[_ClaimBinding, ...]
    affected_claim_ids: tuple[str, ...]
    unchanged_claim_ids: tuple[str, ...]
    status: Literal["unchanged", "review_required", "reissued"]
    monitor_event_ref: ArtifactRef | None = None
    native_reissue_ref: ArtifactRef | None = None
    public_change_ref: ArtifactRef | None = None
    authority_purpose: Literal["decision_basis_revalidation"] = _PURPOSE


class DecisionBasisReissueRead(_Revision):
    """Verified frontier and immutable native revision linkage for one observation."""

    result_ref: ArtifactRef


def _exact(store: FileSystemCAS, ref: ArtifactRef) -> None:
    if ref.manifest_profile_sha256 is None or not store.verify(ref).ok:
        raise ValueError("decision_basis_exact_artifact_unverified")


def _selected(store: FileSystemCAS, ref: ArtifactRef) -> ArtifactRef:
    return ref.model_copy(
        update={
            "manifest_profile_sha256": artifact_manifest_profile_sha256(store.get_manifest(ref))
        }
    )


def _inputs(refs: _Edges) -> list[InputRef]:
    return [input_ref_from_artifact_ref(ref, role=role) for role, ref in refs]


def _read[T: _Model](store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    _exact(store, ref)
    manifest = store.get_manifest(ref)
    if (
        ref.kind != kind
        or ref.media_type != "application/json"
        or manifest.artifact_schema != SchemaInfo(name=kind, version="1.0")
        or manifest.producer != _PRODUCER
    ):
        raise ValueError("decision_basis_owner_schema_mismatch")
    return model.model_validate(load_core_json_artifact(store, ref))


def _check_inputs(store: FileSystemCAS, ref: ArtifactRef, refs: _Edges) -> None:
    if list(store.get_manifest(ref).inputs) != _inputs(refs):
        raise ValueError("decision_basis_manifest_lineage_mismatch")


def _put(store: FileSystemCAS, kind: str, model: _Model, refs: _Edges) -> ArtifactRef:
    return store.put_json(
        model.model_dump(mode="json"),
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1.0"),
            producer=_PRODUCER,
            inputs=_inputs(refs),
        ),
        return_selected_profile=True,
    )


def _bind(
    store: FileSystemCAS, suffix: str, model: _Model, refs: _Edges, retained: ArtifactRef | None
) -> ArtifactRef:
    kind = f"{_KIND_PREFIX}_{suffix}"
    if retained is None:
        return _put(store, kind, model, refs)
    if _read(store, retained, kind, type(model)) != model:
        raise ValueError("decision_basis_consumer_replay_mismatch")
    _check_inputs(store, retained, refs)
    return retained


def _owner_signature(
    store: FileSystemCAS, ref: ArtifactRef, trust: DecisionBasisReissueTrust
) -> None:
    verifier = Ed25519Verifier(strict_identity=True)
    key_id = verifier.load_trusted_key_pem(
        trust.owner_public_key_pem.encode(), identity=trust.owner_id
    )
    signature = store.verify_signature(ref, verifier)
    if (
        not signature.ok
        or signature.key_id != key_id
        or signature.signer_identity != trust.owner_id
    ):
        raise ValueError("decision_basis_owner_signature_unverified")


def _scoped_store(store: FileSystemCAS, scope: InstitutionalEventScope) -> FileSystemCAS:
    owner = store.ownership_scope_evidence()
    expected = {"tenant_id": scope.tenant_id, "cell_id": scope.cell_id}
    if owner == expected and store.has_scoped_read_owner(
        tenant_id=scope.tenant_id, cell_id=scope.cell_id
    ):
        return store
    if owner and owner != expected:
        raise ValueError("decision_basis_cas_owner_scope_mismatch")
    return cast(
        "FileSystemCAS",
        build_artifact_store(
            ArtifactStoreConfig(backend="filesystem", root=str(store.root)),
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
        ),
    )


def _registration_edges(registration: DecisionBasisRegistration) -> list[tuple[str, ArtifactRef]]:
    return [
        ("policy", registration.scope.policy_ref),
        ("baseline_intake", registration.baseline_intake_ref),
        ("original_packet", registration.original_packet_ref),
        ("original_claim_ledger", registration.original_claim_ledger_ref),
    ]


def persist_decision_basis_registration(
    store: FileSystemCAS, registration: DecisionBasisRegistration
) -> ArtifactRef:
    """Prepare the exact scoped denominator for the appointed owner's signature."""
    refs = _registration_edges(registration)
    for _, ref in refs:
        _exact(store, ref)
    return _put(store, f"{_KIND_PREFIX}_registration", registration, refs)


def _revalidation_edges(review: DecisionBasisRevalidation) -> list[tuple[str, ArtifactRef]]:
    return [
        ("registration", review.registration_ref),
        ("current_intake", review.current_intake_ref),
        ("successor_packet", review.successor_packet_ref),
    ]


def persist_decision_basis_revalidation(
    store: FileSystemCAS, review: DecisionBasisRevalidation
) -> ArtifactRef:
    """Prepare successor revalidation content for the appointed owner's signature."""
    refs = _revalidation_edges(review)
    for _, ref in refs:
        _exact(store, ref)
    return _put(store, f"{_KIND_PREFIX}_revalidation", review, refs)


def _member_index(
    intake: InstitutionalEventIntakeRead,
) -> defaultdict[tuple[str, str], dict[str, tuple[ArtifactRef, ...]]]:
    indexed: defaultdict[tuple[str, str], defaultdict[str, list[ArtifactRef]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for row in intake.active_events:
        fact = row.fact
        if (
            isinstance(fact, InstitutionalAct)
            and fact.decision == "adopted"
            and fact.norm_id is not None
            and fact.provision_id is not None
        ):
            indexed[row.event.source_id, fact.provision_id][fact.norm_id].append(row.event_ref)
    return defaultdict(
        dict,
        {
            key: {
                norm_id: tuple(sorted(refs, key=artifact_ref_identity_key))
                for norm_id, refs in values.items()
            }
            for key, values in indexed.items()
        },
    )


def _members(
    selector: DecisionBasisSelector,
    index: dict[tuple[str, str], dict[str, tuple[ArtifactRef, ...]]],
) -> tuple[ArtifactRef, ...]:
    by_norm = index.get((selector.source_id, selector.provision_id), {})
    norms = tuple(sorted(by_norm)) if selector.kind == "query" else tuple(sorted(selector.norm_ids))
    return tuple(ref for norm in norms for ref in by_norm.get(norm, ()))


def _ledger(
    store: FileSystemCAS, packet_ref: ArtifactRef, *, expected_ref: ArtifactRef | None = None
) -> tuple[ArtifactRef, AppendOnlyClaimLedger]:
    _exact(store, packet_ref)
    if packet_ref.kind != "scientist.decision_packet":
        raise ValueError("decision_basis_packet_kind_mismatch")
    payload = load_core_json_artifact(store, packet_ref)
    if not isinstance(payload, dict) or not isinstance(payload.get("claim_ledger_v2_ref"), dict):
        raise ValueError("decision_basis_packet_claim_ledger_required")
    ledger_ref = ArtifactRef.model_validate(payload["claim_ledger_v2_ref"])
    if ledger_ref.manifest_profile_sha256 is None:
        ledger_ref = _selected(store, ledger_ref)
    _exact(store, ledger_ref)
    if ledger_ref.kind != "scientist.claim_ledger_v2" or (
        expected_ref is not None and ledger_ref != expected_ref
    ):
        raise ValueError("decision_basis_packet_claim_ledger_mismatch")
    ledger = AppendOnlyClaimLedger.model_validate(load_core_json_artifact(store, ledger_ref))
    if ledger.run_id != payload.get("run_id"):
        raise ValueError("decision_basis_packet_claim_ledger_subject_mismatch")
    return ledger_ref, ledger


def _result_edges(result: _Revision) -> list[tuple[str, ArtifactRef]]:
    request = result.request
    refs = [
        ("registration", request.registration_ref),
        ("original_packet", request.original_packet_ref),
        ("previous_intake", request.previous_intake_ref),
        ("current_intake", request.current_intake_ref),
    ]
    for role, ref in (
        ("successor_packet", request.successor_packet_ref),
        ("revalidation", request.revalidation_ref),
        ("monitor_event", result.monitor_event_ref),
        ("native_reissue", result.native_reissue_ref),
        ("public_change", result.public_change_ref),
    ):
        if ref is not None:
            refs.append((role, ref))
    for index, binding in enumerate(result.selectors):
        refs.append((f"selector[{index}]", binding.before_ref))
        if binding.delta_ref is not None:
            refs.append((f"delta[{index}]", binding.delta_ref))
    refs.extend(
        (f"claim[{index}]", binding.target_ref) for index, binding in enumerate(result.claims)
    )
    return refs


def _registration(
    store: FileSystemCAS, request: DecisionBasisReissueRequest, trust: DecisionBasisReissueTrust
) -> tuple[DecisionBasisRegistration, AppendOnlyClaimLedger]:
    registration = _read(
        store, request.registration_ref, f"{_KIND_PREFIX}_registration", DecisionBasisRegistration
    )
    _owner_signature(store, request.registration_ref, trust)
    _check_inputs(store, request.registration_ref, _registration_edges(registration))
    if (
        registration.scope != trust.event_trust.scope
        or registration.original_packet_ref != request.original_packet_ref
        or registration.baseline_intake_ref != request.previous_intake_ref
    ):
        raise ValueError("decision_basis_registration_subject_mismatch")
    _, ledger = _ledger(
        store, request.original_packet_ref, expected_ref=registration.original_claim_ledger_ref
    )
    if {claim.claim_id for claim in registration.claims} != {
        claim.claim_id for claim in ledger.current_claims
    }:
        raise ValueError("decision_basis_claim_denominator_mismatch")
    return registration, ledger


def _inputs_for_members(role: str, refs: Iterable[ArtifactRef]) -> list[tuple[str, ArtifactRef]]:
    return [(f"{role}[{index}]", ref) for index, ref in enumerate(refs)]


def _derive_graph(
    store: FileSystemCAS,
    request: DecisionBasisReissueRequest,
    registration: DecisionBasisRegistration,
    previous: InstitutionalEventIntakeRead,
    current: InstitutionalEventIntakeRead,
    retained: _Revision | None,
) -> tuple[
    EpochDependencyGraph,
    TargetDispositionVector,
    tuple[_SelectorBinding, ...],
    tuple[_ClaimBinding, ...],
]:
    # Every reader has a graph target, including readers with no institutional dependency.
    selectors = tuple(
        dict.fromkeys(sel for claim in registration.claims for sel in claim.selectors)
    )
    if retained is not None and (
        len(retained.selectors) != len(selectors)
        or len(retained.claims) != len(registration.claims)
    ):
        raise ValueError("decision_basis_consumer_denominator_mismatch")
    used_sources = {selector.source_id for selector in selectors}
    for view in (previous, current):
        complete = {
            row.source_id for row in view.coverage if row.status == "complete_for_selected_cut"
        }
        if not used_sources <= complete:
            raise ValueError("decision_basis_institutional_source_cut_incomplete")

    old_index = _member_index(previous)
    new_index = _member_index(current)
    selector_bindings: dict[DecisionBasisSelector, _SelectorBinding] = {}
    advisories = []
    epoch_ref = _semantic_hash(
        "polisyos.decision-basis.observed-cut.v1",
        {
            "registration_ref": request.registration_ref,
            "previous_intake_ref": request.previous_intake_ref,
        },
    )
    for index, selector in enumerate(selectors):
        prior = retained.selectors[index] if retained is not None else None
        before = _members(selector, old_index)
        after = _members(selector, new_index)
        before_ref = _bind(
            store,
            "selector_snapshot",
            _SelectorSnapshot(selector=selector, member_refs=before),
            [
                ("registration", request.registration_ref),
                ("previous_intake", request.previous_intake_ref),
                *_inputs_for_members("member", before),
            ],
            prior.before_ref if prior else None,
        )
        delta_ref = None
        if prior is not None and (prior.delta_ref is None) != (before == after):
            raise ValueError("decision_basis_selector_change_mismatch")
        if before != after:
            old_refs = {artifact_ref_identity_key(ref) for ref in before}
            new_refs = {artifact_ref_identity_key(ref) for ref in after}
            delta = _SelectorDelta(
                before_ref=before_ref,
                selector=selector,
                removed_member_refs=tuple(
                    ref for ref in before if artifact_ref_identity_key(ref) not in new_refs
                ),
                added_member_refs=tuple(
                    ref for ref in after if artifact_ref_identity_key(ref) not in old_refs
                ),
            )
            delta_ref = _bind(
                store,
                "selector_delta",
                delta,
                [
                    ("before", before_ref),
                    ("current_intake", request.current_intake_ref),
                    *_inputs_for_members("removed", delta.removed_member_refs),
                    *_inputs_for_members("added", delta.added_member_refs),
                ],
                prior.delta_ref if prior else None,
            )
            advisories.append(
                AdvisoryPerturbationEvent(
                    event_ref=delta_ref,
                    target_ref=before_ref,
                    source_class="legal_change",
                    scope="dependency_descendants",
                    event_kind="supersede",
                    authority_purpose=_PURPOSE,
                    observed_epoch_ref=epoch_ref,
                )
            )
        selector_bindings[selector] = _SelectorBinding(before_ref=before_ref, delta_ref=delta_ref)

    edges = []
    claim_bindings = []
    for index, claim in enumerate(registration.claims):
        prior_claim = retained.claims[index] if retained is not None else None
        target_ref = _bind(
            store,
            "claim_reader",
            claim,
            [
                ("registration", request.registration_ref),
                ("claim_ledger", registration.original_claim_ledger_ref),
            ],
            prior_claim.target_ref if prior_claim else None,
        )
        claim_bindings.append(_ClaimBinding(claim_id=claim.claim_id, target_ref=target_ref))
        for selector in claim.selectors:
            edges.append(
                EpochDependencyEdge(
                    source_ref=selector_bindings[selector].before_ref,
                    target_ref=target_ref,
                    relation=f"institutional_{selector.kind}",
                    authority_purpose=_PURPOSE,
                )
            )
        if not claim.selectors:
            edges.append(
                EpochDependencyEdge(
                    source_ref=request.registration_ref,
                    target_ref=target_ref,
                    relation="independent_registered_claim",
                    authority_purpose=_PURPOSE,
                )
            )
    graph = EpochDependencyGraph(
        edges=tuple(edges),
        denominator_ref=_semantic_hash(
            "polisyos.epoch.dependency-graph.v1", {"edges": tuple(edges)}
        ),
    )
    vector = resolve_owner_target_dispositions(
        advisory_events=advisories, owner_dispositions=(), dependency_graph=graph
    )
    return graph, vector, tuple(selector_bindings.values()), tuple(claim_bindings)


def _successor_ledger(
    store: FileSystemCAS,
    request: DecisionBasisReissueRequest,
    original_ledger: AppendOnlyClaimLedger,
    affected_basis: dict[str, tuple[ArtifactRef, ...]],
    trust: DecisionBasisReissueTrust,
) -> ArtifactRef | None:
    successor = request.successor_packet_ref
    if successor is None:
        return None
    if (
        request.revalidation_ref is None
        or not affected_basis
        or successor == request.original_packet_ref
    ):
        raise ValueError("decision_basis_unverified_successor")
    review = _read(
        store, request.revalidation_ref, f"{_KIND_PREFIX}_revalidation", DecisionBasisRevalidation
    )
    expected = DecisionBasisRevalidation(
        registration_ref=request.registration_ref,
        current_intake_ref=request.current_intake_ref,
        successor_packet_ref=successor,
        affected_claim_ids=tuple(affected_basis),
    )
    if review != expected:
        raise ValueError("decision_basis_successor_review_mismatch")
    _owner_signature(store, request.revalidation_ref, trust)
    _check_inputs(store, request.revalidation_ref, _revalidation_edges(review))
    successor_ledger_ref, successor_ledger = _ledger(store, successor)
    before = {
        claim.claim_id: claim.model_dump(mode="json", exclude={"run_id"})
        for claim in original_ledger.current_claims
    }
    after = {
        claim.claim_id: claim.model_dump(mode="json", exclude={"run_id"})
        for claim in successor_ledger.current_claims
    }
    if (
        before.keys() != after.keys()
        or {key for key in before if before[key] != after[key]} != affected_basis.keys()
    ):
        raise ValueError("decision_basis_successor_claim_frontier_mismatch")
    for claim in successor_ledger.current_claims:
        if claim.claim_id in affected_basis:
            required = (request.current_intake_ref, *affected_basis[claim.claim_id])
            evidence = {artifact_ref_identity_key(ref) for ref in claim.evidence_refs}
            if not {artifact_ref_identity_key(ref) for ref in required} <= evidence:
                raise ValueError("decision_basis_successor_claim_evidence_unbound")
    lifecycle = DecisionValidityService(store)
    old_id = str(request.original_packet_ref.artifact_id)
    new_id = str(successor.artifact_id)
    if (
        lifecycle.read_registered_packet_ref(old_id) != request.original_packet_ref
        or lifecycle.read_registered_packet_ref(new_id) != successor
    ):
        raise ValueError("decision_basis_native_predecessor_unverified")
    old = lifecycle.read_current_projection(old_id)
    new = lifecycle.read_current_projection(new_id)
    if (
        old.superseded_by_ref != new_id
        or new.supersedes_decision_ref != old_id
        or new.decision_lineage_key != old.decision_lineage_key
    ):
        raise ValueError("decision_basis_native_predecessor_unverified")
    return successor_ledger_ref


def _derive(
    store: FileSystemCAS,
    request: DecisionBasisReissueRequest,
    trust: DecisionBasisReissueTrust,
    retained: _Revision | None,
) -> _Revision:
    registration, original_ledger = _registration(store, request, trust)
    previous = read_institutional_event_intake(
        store, request.previous_intake_ref, trust=trust.event_trust
    )
    current = read_institutional_event_intake(
        store, request.current_intake_ref, trust=trust.event_trust
    )
    if (
        previous.request.scope != current.request.scope
        or previous.request.known_at > current.request.known_at
        or previous.request.as_of > current.request.as_of
    ):
        raise ValueError("decision_basis_intake_chronology_mismatch")
    graph, dispositions, selectors, claims = _derive_graph(
        store, request, registration, previous, current, retained
    )
    by_target = {artifact_ref_identity_key(row.target_ref): row for row in dispositions.rows}
    affected_basis = {
        claim.claim_id: by_target[artifact_ref_identity_key(claim.target_ref)].advisory_event_refs
        for claim in claims
        if by_target[artifact_ref_identity_key(claim.target_ref)].disposition == "review_required"
    }
    affected_claim_ids = tuple(affected_basis)
    unaffected_claim_ids = tuple(
        claim.claim_id
        for claim in claims
        if by_target[artifact_ref_identity_key(claim.target_ref)].disposition == "unchanged"
    )
    successor_ledger_ref = _successor_ledger(store, request, original_ledger, affected_basis, trust)
    status = "unchanged"
    monitor_ref = reissue_ref = change_ref = None
    if affected_claim_ids:
        status = "reissued" if successor_ledger_ref is not None else "review_required"
        monitor_ref, reissue_ref, change_ref = _native_reissue(
            store,
            request,
            registration,
            current,
            claims,
            affected_claim_ids,
            unaffected_claim_ids,
            successor_ledger_ref,
            retained,
        )

    return _Revision(
        request=request,
        dependency_graph=graph,
        dispositions=dispositions,
        selectors=selectors,
        claims=claims,
        affected_claim_ids=affected_claim_ids,
        unchanged_claim_ids=unaffected_claim_ids,
        status=status,
        monitor_event_ref=monitor_ref,
        native_reissue_ref=reissue_ref,
        public_change_ref=change_ref,
    )


def _native_reissue(
    store: FileSystemCAS,
    request: DecisionBasisReissueRequest,
    registration: DecisionBasisRegistration,
    current: InstitutionalEventIntakeRead,
    claims: tuple[_ClaimBinding, ...],
    affected_ids: tuple[str, ...],
    unchanged_ids: tuple[str, ...],
    successor_ledger_ref: ArtifactRef | None,
    retained: _Revision | None,
) -> tuple[ArtifactRef, ArtifactRef, ArtifactRef]:
    epoch_ref = _semantic_hash(
        "polisyos.decision-basis.observed-cut.v1",
        {
            "registration_ref": request.registration_ref,
            "previous_intake_ref": request.previous_intake_ref,
        },
    )
    monitor = GovernanceMonitorEvent(
        event_id=_semantic_hash(
            "polisyos.decision-basis.monitor.v1",
            {"epoch_ref": epoch_ref, "current_intake_ref": request.current_intake_ref},
        ),
        event_type="policy_context_drift",
        severity="block",
        decision_packet_ref=request.original_packet_ref,
        affected_claim_ids=list(affected_ids),
        reason=_REASON,
        occurred_at=current.request.known_at,
        observed_epoch_ref=epoch_ref,
        perturbation=LegalChangePerturbation(legal_change_evidence_ref=request.current_intake_ref),
        scope={"case_id": registration.scope.case_id, "authority_purpose": _PURPOSE},
    )
    if retained is None:
        monitor_ref = _selected(store, persist_governance_monitor_event(store, monitor).event_ref)
    else:
        monitor_ref = retained.monitor_event_ref
        if (
            monitor_ref is None
            or resolve_governance_monitor_event(store, monitor_ref).event != monitor
        ):
            raise ValueError("decision_basis_monitor_consumer_mismatch")

    change = _PublicChange(
        claim_ids=affected_ids,
        status="reissued" if successor_ledger_ref is not None else "review_required",
        reason=_REASON,
    )
    if retained is not None and retained.public_change_ref is None:
        raise ValueError("decision_basis_public_change_consumer_missing")
    change_ref = _bind(
        store,
        "revision_diff",
        change,
        [("monitor_event", monitor_ref), ("current_intake", request.current_intake_ref)],
        retained.public_change_ref if retained is not None else None,
    )
    successor_ref = request.successor_packet_ref
    native_status = (
        DecisionValidityStatus.REISSUED
        if successor_ledger_ref is not None
        else DecisionValidityStatus.REVIEW_REQUIRED
    )
    if unchanged_ids:
        native = build_partial_scope_reissue_packet(
            original_decision_packet_ref=request.original_packet_ref,
            original_claim_ledger_ref=registration.original_claim_ledger_ref,
            all_claim_ids=[claim.claim_id for claim in claims],
            monitor_events=[monitor],
            monitor_event_refs=[monitor_ref],
            reason=_REASON,
            new_decision_packet_ref=successor_ref,
            new_claim_ledger_ref=successor_ledger_ref,
            new_evidence_refs=[request.current_intake_ref],
            unchanged_records=[
                claim.target_ref for claim in claims if claim.claim_id in unchanged_ids
            ],
            superseded_refs=[request.original_packet_ref] if successor_ref is not None else [],
            public_diff_refs=[change_ref],
            status=native_status,
            case_id=registration.scope.case_id,
            generated_at=current.request.known_at,
        )
    else:
        native = build_reissue_packet(
            original_decision_packet_ref=request.original_packet_ref,
            original_claim_ledger_ref=registration.original_claim_ledger_ref,
            monitor_event_refs=[monitor_ref],
            reason=_REASON,
            new_decision_packet_ref=successor_ref,
            new_claim_ledger_ref=successor_ledger_ref,
            new_evidence_refs=[request.current_intake_ref],
            public_diff_refs=[change_ref],
            status=native_status,
        )
    native = native.model_copy(update={"created_at": current.request.known_at})
    native_edges = [
        ("original_packet", request.original_packet_ref),
        ("original_claim_ledger", registration.original_claim_ledger_ref),
        ("current_intake", request.current_intake_ref),
        ("monitor_event", monitor_ref),
        ("public_diff", change_ref),
        *_inputs_for_members("unchanged_record", native.unchanged_records),
    ]
    if successor_ref is not None and successor_ledger_ref is not None:
        native_edges.extend(
            [
                ("successor_packet", successor_ref),
                ("successor_claim_ledger", successor_ledger_ref),
            ]
        )
    if retained is None:
        reissue_ref = _selected(
            store, persist_reissue_packet(store, native, inputs=_inputs(native_edges))
        )
    else:
        reissue_ref = retained.native_reissue_ref
        if reissue_ref is None or reissue_ref.kind != "scientist.reissue_packet":
            raise ValueError("decision_basis_native_reissue_consumer_missing")
        _exact(store, reissue_ref)
        _check_inputs(store, reissue_ref, native_edges)
        if load_reissue_packet(store, reissue_ref) != native:
            raise ValueError("decision_basis_native_reissue_consumer_mismatch")
    return monitor_ref, reissue_ref, change_ref


def execute_decision_basis_reissue(
    store: FileSystemCAS, request: DecisionBasisReissueRequest, *, trust: DecisionBasisReissueTrust
) -> ArtifactRef:
    """Persist a scoped advisory or read back an already-issued native successor."""
    scope = trust.event_trust.scope
    with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
        scoped = _scoped_store(store, scope)
        projection = _derive(scoped, request, trust, None)
        return _put(scoped, f"{_KIND_PREFIX}_reissue", projection, _result_edges(projection))


def read_decision_basis_reissue(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: DecisionBasisReissueTrust
) -> DecisionBasisReissueRead:
    """Replay source cuts and every consumer edge against the retained native result."""
    scope = trust.event_trust.scope
    with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
        scoped = _scoped_store(store, scope)
        stored = _read(scoped, ref, f"{_KIND_PREFIX}_reissue", _Revision)
        _check_inputs(scoped, ref, _result_edges(stored))
        replayed = _derive(scoped, stored.request, trust, stored)
        if stored != replayed:
            raise ValueError("decision_basis_reissue_projection_mismatch")
        return DecisionBasisReissueRead(result_ref=ref, **replayed.model_dump())
