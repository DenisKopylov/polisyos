"""Canonical owner input readers for first-execution epoch transitions.

CAS enumeration discovers candidates; exact native history establishes epoch
membership.  Certificate completeness comes from the canonical issuance owner.
Advisory bytes never establish a target owner's adjudicated action.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Protocol, Self

from pydantic import model_validator

from polisyos.core import artifacts

# isort: split
import polisyos.runtime.quality.epoch_validity_cascade as cascade

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.runtime.quality.semantic_epoch import (
        SemanticEpochHistoryRepository,
        SemanticEpochManifest,
    )

ArtifactRef = artifacts.ArtifactRef
Digest = cascade.Digest
_NATIVE_BASIS_EVENT_KIND = "polisyos.epoch.native_semantic_basis_change_event"
_NATIVE_BASIS_EVENT_DOMAIN = "polisyos.epoch.native-semantic-basis-change-event.v1"


class ResolvedEpochTransitionSource(cascade._StrictModel):
    """Exact native owner inputs selected for one fresh transition execution."""

    previous_epoch_manifest_ref: ArtifactRef
    current_epoch_production_receipt_ref: ArtifactRef
    previous_epoch_ref: Digest
    current_epoch_ref: Digest
    authority_purpose: str
    requested_query_context_ref: Digest


def _complete_artifact_refs(store: artifacts.ArtifactStore) -> tuple[ArtifactRef, ...]:
    identities = store.iter_artifact_ids()
    if len(identities) != len(set(map(str, identities))):
        raise ValueError("epoch_input_artifact_index_duplicate")
    refs = []
    for artifact_id in sorted(identities, key=str):
        manifest = store.get_manifest(artifact_id)
        if manifest.artifact_id != artifact_id:
            raise ValueError("epoch_input_artifact_index_mismatch")
        refs.append(
            ArtifactRef(artifact_id=artifact_id, kind=manifest.kind, media_type=manifest.media_type)
        )
    return tuple(refs)


class CanonicalEpochTransitionSourceResolver:
    """Derive a unique receipt/predecessor pair from complete existing owners."""

    def __init__(
        self,
        *,
        artifacts: artifacts.ArtifactStore,
        history: SemanticEpochHistoryRepository,
    ) -> None:
        self._artifacts = artifacts
        self._adapter = cascade.FileSemanticEpochTransitionHistoryAdapter(
            artifacts=artifacts, history=history
        )

    def resolve_transition_source(
        self,
        *,
        requested_query_context_ref: Digest,
        authority_purpose: str,
    ) -> ResolvedEpochTransitionSource:
        """Resolve every receipt candidate; refuse corrupt or ambiguous evidence."""

        candidates = []
        for ref in _complete_artifact_refs(self._artifacts):
            if ref.kind != "epoch.production_receipt":
                continue
            # Validate before filtering, so malformed same-kind records are not
            # quietly dropped from the purported complete source population.
            receipt = self._adapter._read_production_receipt(ref)
            if receipt.requested_query_context_ref != requested_query_context_ref:
                continue
            if receipt.status not in {"appended", "no_change"}:
                continue
            if receipt.semantic_manifest_ref is None:
                raise ValueError("epoch_transition_source_positive_manifest_missing")
            current = self._adapter._read_semantic_manifest(receipt.semantic_manifest_ref)
            if current.authority_purpose != authority_purpose:
                continue
            if current.requested_query_context_ref != requested_query_context_ref:
                raise ValueError("epoch_transition_source_query_mismatch")
            entries = self._adapter._validate_scope_history(
                current=current, authority_purpose=authority_purpose
            )
            if len(current.predecessor_refs) != 1:
                raise ValueError("epoch_transition_source_predecessor_not_unique")
            previous_rows = [row for row in entries if row.epoch_ref == current.predecessor_refs[0]]
            if len(previous_rows) != 1:
                raise ValueError("epoch_transition_source_predecessor_not_unique")
            previous, checked_current = self._adapter.resolve_transition_manifests(
                previous_epoch_ref=previous_rows[0].manifest_ref,
                current_epoch_receipt_ref=ref,
                authority_purpose=authority_purpose,
            )
            candidates.append(
                ResolvedEpochTransitionSource(
                    previous_epoch_manifest_ref=previous_rows[0].manifest_ref,
                    current_epoch_production_receipt_ref=ref,
                    previous_epoch_ref=previous.epoch_ref,
                    current_epoch_ref=checked_current.epoch_ref,
                    authority_purpose=authority_purpose,
                    requested_query_context_ref=requested_query_context_ref,
                )
            )
        if len(candidates) != 1:
            raise ValueError("epoch_transition_source_absent_or_ambiguous")
        return candidates[0]

    def resolve_transition_manifests(
        self,
        source: ResolvedEpochTransitionSource,
    ) -> tuple[SemanticEpochManifest, SemanticEpochManifest]:
        """Reconcile a selected source against the actual native history again."""

        previous, current = self._adapter.resolve_transition_manifests(
            previous_epoch_ref=source.previous_epoch_manifest_ref,
            current_epoch_receipt_ref=source.current_epoch_production_receipt_ref,
            authority_purpose=source.authority_purpose,
        )
        if (
            previous.epoch_ref != source.previous_epoch_ref
            or current.epoch_ref != source.current_epoch_ref
            or current.requested_query_context_ref != source.requested_query_context_ref
        ):
            raise ValueError("epoch_native_source_binding_mismatch")
        return previous, current


class EpochCertificateIssuanceInventory(Protocol):
    """Canonical issuance owner; its complete durable index is the denominator."""

    def resolve_complete_epoch_dependencies(
        self,
        *,
        previous_epoch_ref: str,
        authority_purpose: str,
    ) -> cascade.EpochDependencyDenominatorReceipt: ...


class CanonicalEpochDependencyDenominatorProvider:
    """Freeze the actual issuance owner's complete previous-epoch population."""

    def __init__(
        self,
        *,
        issuance_owner: EpochCertificateIssuanceInventory,
        source: ResolvedEpochTransitionSource,
    ) -> None:
        self._owner = issuance_owner
        self._source = source
        self._frozen: cascade.EpochDependencyDenominatorReceipt | None = None

    def resolve_complete_epoch_dependencies(
        self,
        *,
        authority_purpose: str,
        requested_query_context_ref: Digest,
    ) -> cascade.EpochDependencyDenominatorReceipt:
        """Bind the transition query without filtering on the older issuance query."""

        if (
            authority_purpose != self._source.authority_purpose
            or requested_query_context_ref != self._source.requested_query_context_ref
        ):
            raise ValueError("epoch_dependency_source_context_mismatch")
        if self._frozen is None:
            receipt = cascade.EpochDependencyDenominatorReceipt.model_validate(
                self._owner.resolve_complete_epoch_dependencies(
                    previous_epoch_ref=self._source.previous_epoch_ref,
                    authority_purpose=authority_purpose,
                ).model_dump(mode="json")
            )
            if not receipt.certificate_bindings or not receipt.target_refs:
                raise ValueError("dependency_denominator_unresolved")
            if any(
                binding.epoch_ref != self._source.previous_epoch_ref
                or binding.authority_purpose != authority_purpose
                for binding in receipt.certificate_bindings
            ):
                raise ValueError("epoch_dependency_issuance_binding_mismatch")
            if any(
                edge.authority_purpose != authority_purpose
                for edge in receipt.dependency_graph.edges
            ):
                raise ValueError("epoch_dependency_edge_purpose_mismatch")
            self._frozen = receipt
        return self._frozen


def _native_semantic_basis_hashes(
    previous: SemanticEpochManifest,
    current: SemanticEpochManifest,
) -> tuple[Digest, Digest]:
    """Hash the exact native owner's fixed semantic values for both epochs."""

    def semantic_values(manifest: SemanticEpochManifest) -> dict[str, object]:
        return {
            "boundary_semantic_hashes": manifest.boundary_semantic_hashes,
            "facet_semantic_hashes": manifest.facet_semantic_hashes,
        }

    return (
        cascade._semantic_hash(
            "polisyos.epoch.native-semantic-values.v1", semantic_values(previous)
        ),
        cascade._semantic_hash(
            "polisyos.epoch.native-semantic-values.v1", semantic_values(current)
        ),
    )


class EpochOwnerDispositionEvidenceReader(Protocol):
    """Independent purpose-scoped target-owner admission, separate from inventory."""

    def resolve_admitted_owner_disposition(
        self,
        *,
        owner_evidence_ref: ArtifactRef,
        authority_purpose: str,
        requested_query_context_ref: Digest,
    ) -> cascade.OwnerAdjudicatedTargetDisposition: ...


class NativeEpochSemanticBasisDelta(cascade._StrictModel):
    """Exact semantic-value delta for owner-registered full-basis dependents.

    This is native computation evidence.  It is not an advisory event or an
    adjudicated action, and cannot cross those consumer boundaries by itself.
    """

    source: ResolvedEpochTransitionSource
    dependency_receipt_ref: ArtifactRef
    dependency_receipt_content_hash: Digest
    previous_semantic_basis_hash: Digest
    current_semantic_basis_hash: Digest
    affected_target_refs: tuple[ArtifactRef, ...]
    delta_content_hash: Digest

    @model_validator(mode="after")
    def _content_bound(self) -> Self:
        expected = cascade._semantic_hash(
            "polisyos.epoch.native-semantic-basis-delta.v1",
            self.model_dump(mode="json", exclude={"delta_content_hash"}),
        )
        if self.delta_content_hash != expected:
            raise ValueError("epoch_native_basis_delta_content_mismatch")
        return self


class NativeEpochSemanticBasisDeltaProvider:
    """Compute CB-C03A affectedness through actual full-manifest issuance edges."""

    def __init__(
        self,
        *,
        artifacts: artifacts.ArtifactStore,
        source_resolver: CanonicalEpochTransitionSourceResolver,
        dependency_inventory: CanonicalEpochDependencyDenominatorProvider,
    ) -> None:
        self._artifacts = artifacts
        self._sources = source_resolver
        self._dependencies = dependency_inventory

    def produce_and_persist(
        self,
        *,
        authority_purpose: str,
        requested_query_context_ref: Digest,
    ) -> ArtifactRef:
        """Bind owner semantic values and registered exact dependents before emission."""

        source = self._sources.resolve_transition_source(
            authority_purpose=authority_purpose,
            requested_query_context_ref=requested_query_context_ref,
        )
        previous, current = self._sources.resolve_transition_manifests(source)
        dependencies = self._dependencies.resolve_complete_epoch_dependencies(
            authority_purpose=authority_purpose,
            requested_query_context_ref=requested_query_context_ref,
        )
        if not dependencies.certificate_bindings or not dependencies.dependency_graph.edges:
            raise ValueError("epoch_native_full_basis_dependency_not_established")
        if any(
            edge.source_ref != source.previous_epoch_manifest_ref
            or edge.relation != "invalidates_issuance_basis"
            or edge.authority_purpose != authority_purpose
            for edge in dependencies.dependency_graph.edges
        ):
            raise ValueError("epoch_native_full_basis_dependency_not_established")
        if any(
            binding.epoch_ref != previous.epoch_ref
            or binding.authority_purpose != authority_purpose
            for binding in dependencies.certificate_bindings
        ):
            raise ValueError("epoch_native_full_basis_dependency_not_established")
        previous_basis, current_basis = _native_semantic_basis_hashes(previous, current)
        changed = previous_basis != current_basis
        if not changed:
            # Equal semantic values do not establish that a different coordinate,
            # registry or an unknown future identity field is irrelevant.  Only
            # query/predecessor bookkeeping is exempt from this comparison.
            omitted = {"requested_query_context_ref", "predecessor_refs"}
            old_context = {
                key: value
                for key, value in previous.identity_payload().items()
                if key not in omitted
            }
            new_context = {
                key: value
                for key, value in current.identity_payload().items()
                if key not in omitted
            }
            if old_context != new_context:
                raise ValueError("epoch_native_basis_comparison_not_established")
        dependency_ref, _, _ = cascade._persist_model(
            store=self._artifacts,
            value=dependencies,
            kind="polisyos.epoch.transition_dependency_receipt",
            selected_profile=True,
        )
        payload = {
            "source": source,
            "dependency_receipt_ref": dependency_ref,
            "dependency_receipt_content_hash": str(dependency_ref.artifact_id),
            "previous_semantic_basis_hash": previous_basis,
            "current_semantic_basis_hash": current_basis,
            "affected_target_refs": dependencies.target_refs if changed else (),
        }
        delta = NativeEpochSemanticBasisDelta(
            **payload,
            delta_content_hash=cascade._semantic_hash(
                "polisyos.epoch.native-semantic-basis-delta.v1", payload
            ),
        )
        ref, _, _ = cascade._persist_model(
            store=self._artifacts,
            value=delta,
            kind="polisyos.epoch.native_semantic_basis_delta",
            selected_profile=True,
        )
        if self.resolve_exact(delta_ref=ref) != delta:
            raise ValueError("epoch_native_basis_delta_readback_mismatch")
        return ref

    def resolve_exact(self, *, delta_ref: ArtifactRef) -> NativeEpochSemanticBasisDelta:
        """Read frozen computation bytes; this does not admit an action or event."""

        delta = cascade._read_model(
            store=self._artifacts,
            ref=delta_ref,
            model=NativeEpochSemanticBasisDelta,
            kind="polisyos.epoch.native_semantic_basis_delta",
        )
        if not isinstance(delta, NativeEpochSemanticBasisDelta):
            raise ValueError("epoch_native_basis_delta_readback_mismatch")
        return delta

    def resolve_current_source(
        self,
        *,
        authority_purpose: str,
        requested_query_context_ref: Digest,
    ) -> ResolvedEpochTransitionSource:
        """Resolve the exact current owner source for one event-consumption query."""

        return self._sources.resolve_transition_source(
            authority_purpose=authority_purpose,
            requested_query_context_ref=requested_query_context_ref,
        )

    def resolve_current_semantic_basis_hashes(
        self, *, source: ResolvedEpochTransitionSource
    ) -> tuple[Digest, Digest]:
        """Recompute both basis hashes from the exact current semantic manifests."""

        previous, current = self._sources.resolve_transition_manifests(source)
        return _native_semantic_basis_hashes(previous, current)


class NativeEpochSemanticBasisChangeEvent(cascade._StrictModel):
    """Persisted, target-scoped cause linked to the native basis and owner denominator."""

    schema_version: Literal["polisyos.epoch.native-semantic-basis-change-event.v1"] = (
        "polisyos.epoch.native-semantic-basis-change-event.v1"
    )
    source: ResolvedEpochTransitionSource
    delta_ref: ArtifactRef
    delta_content_hash: Digest
    dependency_receipt_ref: ArtifactRef
    dependency_receipt_content_hash: Digest
    target_ref: ArtifactRef
    previous_semantic_basis_hash: Digest
    current_semantic_basis_hash: Digest
    authority_purpose: str
    requested_query_context_ref: Digest
    event_content_hash: Digest

    @model_validator(mode="after")
    def _content_bound(self) -> Self:
        if (
            self.authority_purpose != self.source.authority_purpose
            or self.requested_query_context_ref != self.source.requested_query_context_ref
        ):
            raise ValueError("epoch_native_basis_event_source_context_mismatch")
        if (
            self.delta_ref.kind != "polisyos.epoch.native_semantic_basis_delta"
            or self.delta_ref.manifest_profile_sha256 is None
            or self.dependency_receipt_ref.kind != "polisyos.epoch.transition_dependency_receipt"
            or self.dependency_receipt_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("epoch_native_basis_event_selected_input_missing")
        if self.previous_semantic_basis_hash == self.current_semantic_basis_hash:
            raise ValueError("epoch_native_basis_event_requires_changed_semantics")
        expected = cascade._semantic_hash(
            _NATIVE_BASIS_EVENT_DOMAIN,
            self.model_dump(mode="json", exclude={"event_content_hash"}),
        )
        if self.event_content_hash != expected:
            raise ValueError("epoch_native_basis_event_content_mismatch")
        return self


def _native_basis_event_content_hash(
    *,
    source: ResolvedEpochTransitionSource,
    delta_ref: ArtifactRef,
    delta_content_hash: Digest,
    dependency_receipt_ref: ArtifactRef,
    dependency_receipt_content_hash: Digest,
    target_ref: ArtifactRef,
    previous_semantic_basis_hash: Digest,
    current_semantic_basis_hash: Digest,
    authority_purpose: str,
    requested_query_context_ref: Digest,
) -> Digest:
    """Hash the same JSON-mode field projection validated by the event model."""

    payload = {
        "schema_version": "polisyos.epoch.native-semantic-basis-change-event.v1",
        "source": source.model_dump(mode="json"),
        "delta_ref": delta_ref.model_dump(mode="json"),
        "delta_content_hash": delta_content_hash,
        "dependency_receipt_ref": dependency_receipt_ref.model_dump(mode="json"),
        "dependency_receipt_content_hash": dependency_receipt_content_hash,
        "target_ref": target_ref.model_dump(mode="json"),
        "previous_semantic_basis_hash": previous_semantic_basis_hash,
        "current_semantic_basis_hash": current_semantic_basis_hash,
        "authority_purpose": authority_purpose,
        "requested_query_context_ref": requested_query_context_ref,
    }
    return cascade._semantic_hash(_NATIVE_BASIS_EVENT_DOMAIN, payload)


def _native_basis_event_inputs(
    *, delta_ref: ArtifactRef, dependency_receipt_ref: ArtifactRef
) -> tuple[artifacts.InputRef, ...]:
    return (
        artifacts.input_ref_from_artifact_ref(delta_ref, role="native_semantic_basis_delta"),
        artifacts.input_ref_from_artifact_ref(
            dependency_receipt_ref, role="epoch_dependency_receipt"
        ),
    )


def _resolve_current_dependency_receipt(
    *,
    dependency_inventory: cascade.EpochDependencyDenominatorProvider,
    authority_purpose: str,
    requested_query_context_ref: Digest,
) -> cascade.EpochDependencyDenominatorReceipt:
    receipt = dependency_inventory.resolve_complete_epoch_dependencies(
        authority_purpose=authority_purpose,
        requested_query_context_ref=requested_query_context_ref,
    )
    return cascade.EpochDependencyDenominatorReceipt.model_validate(receipt.model_dump(mode="json"))


def _read_native_basis_change_event_artifact(
    *, store: artifacts.ArtifactStore, ref: ArtifactRef
) -> NativeEpochSemanticBasisChangeEvent:
    manifest = store.get_manifest(ref)
    manifest_inputs = getattr(manifest, "inputs", None)
    if not isinstance(manifest_inputs, list):
        raise ValueError("epoch_native_basis_event_input_closure_missing")
    event = cascade._read_model(
        store=store,
        ref=ref,
        model=NativeEpochSemanticBasisChangeEvent,
        kind=_NATIVE_BASIS_EVENT_KIND,
        input_closure=cascade.core_contracts.epoch._ExactManifestInputClosure(
            tuple(manifest_inputs)
        ),
    )
    if not isinstance(event, NativeEpochSemanticBasisChangeEvent):
        raise ValueError("epoch_native_basis_event_readback_mismatch")
    expected_inputs = _native_basis_event_inputs(
        delta_ref=event.delta_ref,
        dependency_receipt_ref=event.dependency_receipt_ref,
    )
    if manifest.inputs != list(expected_inputs):
        raise ValueError("epoch_native_basis_event_input_closure_mismatch")
    return event


def _verify_native_basis_change_event_context(
    *,
    store: artifacts.ArtifactStore,
    event: NativeEpochSemanticBasisChangeEvent,
    delta_ref: ArtifactRef,
    delta: NativeEpochSemanticBasisDelta,
    native_basis: NativeEpochSemanticBasisDeltaProvider,
    dependency_receipt: cascade.EpochDependencyDenominatorReceipt,
    current_source: ResolvedEpochTransitionSource,
    authority_purpose: str,
    requested_query_context_ref: Digest,
) -> NativeEpochSemanticBasisChangeEvent:
    """Bind one retained event back to the resolved source and full owner denominator."""

    if (
        event.delta_ref != delta_ref
        or event.delta_content_hash != delta.delta_content_hash
        or event.source != delta.source
        or event.source != current_source
        or event.dependency_receipt_ref != delta.dependency_receipt_ref
        or event.dependency_receipt_content_hash != delta.dependency_receipt_content_hash
        or delta.dependency_receipt_content_hash != str(delta.dependency_receipt_ref.artifact_id)
        or event.previous_semantic_basis_hash != delta.previous_semantic_basis_hash
        or event.current_semantic_basis_hash != delta.current_semantic_basis_hash
        or event.authority_purpose != authority_purpose
        or event.requested_query_context_ref != requested_query_context_ref
    ):
        raise ValueError("epoch_native_basis_event_delta_binding_mismatch")
    if (
        delta.previous_semantic_basis_hash,
        delta.current_semantic_basis_hash,
    ) != native_basis.resolve_current_semantic_basis_hashes(source=current_source):
        raise ValueError("epoch_native_basis_event_semantic_values_mismatch")
    persisted_dependencies = cascade._read_model(
        store=store,
        ref=event.dependency_receipt_ref,
        model=cascade.EpochDependencyDenominatorReceipt,
        kind="polisyos.epoch.transition_dependency_receipt",
    )
    if not isinstance(persisted_dependencies, cascade.EpochDependencyDenominatorReceipt):
        raise ValueError("epoch_native_basis_event_dependency_receipt_unavailable")
    if persisted_dependencies != dependency_receipt:
        raise ValueError("epoch_native_basis_event_dependency_denominator_mismatch")
    expected_target_refs = cascade._epoch_dependency_target_refs(
        dependency_receipt.dependency_graph
    )
    if (
        dependency_receipt.target_refs != expected_target_refs
        or not dependency_receipt.certificate_bindings
        or not dependency_receipt.dependency_graph.edges
        or any(
            binding.epoch_ref != current_source.previous_epoch_ref
            or binding.authority_purpose != authority_purpose
            for binding in dependency_receipt.certificate_bindings
        )
        or any(
            edge.source_ref != current_source.previous_epoch_manifest_ref
            or edge.relation != "invalidates_issuance_basis"
            or edge.authority_purpose != authority_purpose
            for edge in dependency_receipt.dependency_graph.edges
        )
        or delta.affected_target_refs != expected_target_refs
        or event.target_ref not in expected_target_refs
    ):
        raise ValueError("epoch_native_basis_event_target_membership_mismatch")
    if delta.previous_semantic_basis_hash == delta.current_semantic_basis_hash:
        raise ValueError("epoch_native_basis_event_requires_changed_semantics")
    return event


def resolve_native_semantic_basis_change_event(
    *,
    store: artifacts.ArtifactStore,
    ref: ArtifactRef,
    native_basis: NativeEpochSemanticBasisDeltaProvider,
    dependency_inventory: cascade.EpochDependencyDenominatorProvider,
    authority_purpose: str,
    requested_query_context_ref: Digest,
) -> NativeEpochSemanticBasisChangeEvent:
    """Resolve one exact event against current native and issuance owners."""

    event = _read_native_basis_change_event_artifact(store=store, ref=ref)
    if (
        event.authority_purpose != authority_purpose
        or event.requested_query_context_ref != requested_query_context_ref
    ):
        raise ValueError("epoch_native_basis_event_query_or_purpose_mismatch")
    current_source = native_basis.resolve_current_source(
        authority_purpose=authority_purpose,
        requested_query_context_ref=requested_query_context_ref,
    )
    delta = native_basis.resolve_exact(delta_ref=event.delta_ref)
    dependency_receipt = _resolve_current_dependency_receipt(
        dependency_inventory=dependency_inventory,
        authority_purpose=authority_purpose,
        requested_query_context_ref=requested_query_context_ref,
    )
    return _verify_native_basis_change_event_context(
        store=store,
        event=event,
        delta_ref=event.delta_ref,
        delta=delta,
        native_basis=native_basis,
        dependency_receipt=dependency_receipt,
        current_source=current_source,
        authority_purpose=authority_purpose,
        requested_query_context_ref=requested_query_context_ref,
    )


def persist_native_semantic_basis_change_events(
    *,
    store: artifacts.ArtifactStore,
    delta_ref: ArtifactRef,
    delta: NativeEpochSemanticBasisDelta,
    native_basis: NativeEpochSemanticBasisDeltaProvider,
    dependency_inventory: cascade.EpochDependencyDenominatorProvider,
    authority_purpose: str,
    requested_query_context_ref: Digest,
) -> tuple[cascade.AdvisoryPerturbationEvent, ...]:
    """Persist one distinct, reviewed advisory for each exact affected owner target."""

    current_source = native_basis.resolve_current_source(
        authority_purpose=authority_purpose,
        requested_query_context_ref=requested_query_context_ref,
    )
    resolved_delta = native_basis.resolve_exact(delta_ref=delta_ref)
    dependency_receipt = _resolve_current_dependency_receipt(
        dependency_inventory=dependency_inventory,
        authority_purpose=authority_purpose,
        requested_query_context_ref=requested_query_context_ref,
    )
    if resolved_delta != delta or delta.source != current_source:
        raise ValueError("epoch_native_basis_event_source_delta_mismatch")
    if (
        delta.previous_semantic_basis_hash,
        delta.current_semantic_basis_hash,
    ) != native_basis.resolve_current_semantic_basis_hashes(source=current_source):
        raise ValueError("epoch_native_basis_event_semantic_values_mismatch")
    persisted_dependencies = cascade._read_model(
        store=store,
        ref=delta.dependency_receipt_ref,
        model=cascade.EpochDependencyDenominatorReceipt,
        kind="polisyos.epoch.transition_dependency_receipt",
    )
    if persisted_dependencies != dependency_receipt:
        raise ValueError("epoch_native_basis_event_dependency_denominator_mismatch")
    expected_target_refs = cascade._epoch_dependency_target_refs(
        dependency_receipt.dependency_graph
    )
    if delta.previous_semantic_basis_hash == delta.current_semantic_basis_hash:
        if delta.affected_target_refs:
            raise ValueError("epoch_native_basis_event_unchanged_basis_has_targets")
        return ()
    if (
        delta.affected_target_refs != expected_target_refs
        or dependency_receipt.target_refs != expected_target_refs
    ):
        raise ValueError("epoch_native_basis_event_target_denominator_mismatch")

    advisories: list[cascade.AdvisoryPerturbationEvent] = []
    for target_ref in expected_target_refs:
        payload = {
            "source": delta.source,
            "delta_ref": delta_ref,
            "delta_content_hash": delta.delta_content_hash,
            "dependency_receipt_ref": delta.dependency_receipt_ref,
            "dependency_receipt_content_hash": delta.dependency_receipt_content_hash,
            "target_ref": target_ref,
            "previous_semantic_basis_hash": delta.previous_semantic_basis_hash,
            "current_semantic_basis_hash": delta.current_semantic_basis_hash,
            "authority_purpose": authority_purpose,
            "requested_query_context_ref": requested_query_context_ref,
        }
        event = NativeEpochSemanticBasisChangeEvent(
            **payload,
            event_content_hash=_native_basis_event_content_hash(**payload),
        )
        event_ref, _, _ = cascade._persist_model(
            store=store,
            value=event,
            kind=_NATIVE_BASIS_EVENT_KIND,
            inputs=_native_basis_event_inputs(
                delta_ref=delta_ref,
                dependency_receipt_ref=delta.dependency_receipt_ref,
            ),
            selected_profile=True,
        )
        readback = _read_native_basis_change_event_artifact(store=store, ref=event_ref)
        _verify_native_basis_change_event_context(
            store=store,
            event=readback,
            delta_ref=delta_ref,
            delta=delta,
            native_basis=native_basis,
            dependency_receipt=dependency_receipt,
            current_source=current_source,
            authority_purpose=authority_purpose,
            requested_query_context_ref=requested_query_context_ref,
        )
        advisories.append(
            cascade.AdvisoryPerturbationEvent(
                event_ref=event_ref,
                target_ref=target_ref,
                source_class="semantic_basis_change",
                scope="instance",
                event_kind="annotation_only",
                authority_purpose=authority_purpose,
                observed_epoch_ref=delta.source.previous_epoch_ref,
            )
        )

    if tuple(row.target_ref for row in advisories) != expected_target_refs:
        raise ValueError("epoch_native_basis_event_target_count_mismatch")
    event_ids = tuple(cascade._artifact_ref_identity(row.event_ref) for row in advisories)
    if len(event_ids) != len(set(event_ids)):
        raise ValueError("epoch_native_basis_event_duplicate_target_event")
    return tuple(advisories)


class CanonicalEpochPerturbationAdjudicationProvider:
    """Reconcile all persisted advisories with a configured admitting owner reader.

    An empty owner slot supplies no complete native perturbation basis.  The
    separate advisory reader remains available at candidate/review strength.
    A supplied owner reader is an admission port, not caller-authored DTOs.
    """

    def __init__(
        self,
        *,
        artifacts: artifacts.ArtifactStore,
        dependency_inventory: cascade.EpochDependencyDenominatorProvider,
        owner_admissions: cascade.EpochPerturbationAdjudicationProvider | None = None,
        owner_evidence: EpochOwnerDispositionEvidenceReader | None = None,
        native_basis: NativeEpochSemanticBasisDeltaProvider | None = None,
    ) -> None:
        self._artifacts = artifacts
        self._dependencies = dependency_inventory
        self._owners = owner_admissions
        self._owner_evidence = owner_evidence
        self._native_basis = native_basis

    def resolve_monitor_advisories(
        self,
        *,
        authority_purpose: str,
        requested_query_context_ref: Digest,
    ) -> tuple[cascade.AdvisoryPerturbationEvent, ...]:
        """Read persisted monitor signals without claiming native-basis completeness."""

        from polisyos.scientist import (
            GOVERNANCE_MONITOR_EVENT_KIND,
            resolve_governance_monitor_event,
        )

        dependencies = self._dependencies.resolve_complete_epoch_dependencies(
            authority_purpose=authority_purpose,
            requested_query_context_ref=requested_query_context_ref,
        )
        nodes = {
            cascade._artifact_ref_identity(ref)
            for edge in dependencies.dependency_graph.edges
            for ref in (edge.source_ref, edge.target_ref)
        }
        events: dict[cascade._ArtifactRefKey, cascade.AdvisoryPerturbationEvent] = {}
        refs = _complete_artifact_refs(self._artifacts)
        for ref in refs:
            if ref.kind == GOVERNANCE_MONITOR_EVENT_KIND:
                persisted = resolve_governance_monitor_event(self._artifacts, ref)
                if persisted.event.perturbation is None:
                    continue
                advisory = cascade.advisory_perturbation_from_monitor_event(persisted)
            elif ref.kind == cascade._ADVISORY_EVENT_KIND:
                advisory = cascade.resolve_advisory_perturbation_event(
                    store=self._artifacts, ref=ref
                )
                persisted = resolve_governance_monitor_event(self._artifacts, advisory.event_ref)
                if cascade.advisory_perturbation_from_monitor_event(persisted) != advisory:
                    raise ValueError("epoch_advisory_native_source_mismatch")
            else:
                continue
            if cascade._artifact_ref_identity(advisory.target_ref) not in nodes:
                continue
            if advisory.authority_purpose != authority_purpose:
                raise ValueError("epoch_advisory_authority_purpose_mismatch")
            key = cascade._artifact_ref_identity(advisory.event_ref)
            if key in events and events[key] != advisory:
                raise ValueError("epoch_advisory_native_source_conflict")
            events[key] = advisory
            cascade.persist_advisory_perturbation_event(
                store=self._artifacts, persisted_monitor_event=persisted
            )
        event_rows = tuple(
            sorted(
                events.values(),
                key=lambda row: (
                    cascade._artifact_ref_identity(row.event_ref),
                    cascade._artifact_ref_identity(row.target_ref),
                    row.authority_purpose,
                ),
            )
        )
        return event_rows

    def resolve_complete_owner_adjudications(
        self,
        *,
        authority_purpose: str,
        requested_query_context_ref: Digest,
    ) -> cascade.EpochPerturbationAdjudicationReceipt:
        """Require the native/target owners' complete independently resolved basis."""

        if self._native_basis is None:
            raise ValueError("epoch_native_perturbation_basis_not_established")
        delta_ref = self._native_basis.produce_and_persist(
            authority_purpose=authority_purpose,
            requested_query_context_ref=requested_query_context_ref,
        )
        delta = self._native_basis.resolve_exact(delta_ref=delta_ref)
        dependencies = self._dependencies.resolve_complete_epoch_dependencies(
            authority_purpose=authority_purpose,
            requested_query_context_ref=requested_query_context_ref,
        )
        dependencies = cascade.EpochDependencyDenominatorReceipt.model_validate(
            dependencies.model_dump(mode="json")
        )
        event_rows = self.resolve_monitor_advisories(
            authority_purpose=authority_purpose,
            requested_query_context_ref=requested_query_context_ref,
        )
        native_events = persist_native_semantic_basis_change_events(
            store=self._artifacts,
            delta_ref=delta_ref,
            delta=delta,
            native_basis=self._native_basis,
            dependency_inventory=self._dependencies,
            authority_purpose=authority_purpose,
            requested_query_context_ref=requested_query_context_ref,
        )
        event_rows = tuple(
            sorted(
                (*event_rows, *native_events),
                key=lambda row: (
                    cascade._artifact_ref_identity(row.event_ref),
                    cascade._artifact_ref_identity(row.target_ref),
                    row.authority_purpose,
                ),
            )
        )
        event_keys = tuple(
            (
                cascade._artifact_ref_identity(row.event_ref),
                cascade._artifact_ref_identity(row.target_ref),
                row.authority_purpose,
            )
            for row in event_rows
        )
        if len(event_keys) != len(set(event_keys)):
            raise ValueError("epoch_advisory_event_union_duplicate")
        owners: tuple[cascade.OwnerAdjudicatedTargetDisposition, ...] = ()
        if self._owners is not None:
            admitted = cascade.EpochPerturbationAdjudicationReceipt.model_validate(
                self._owners.resolve_complete_owner_adjudications(
                    authority_purpose=authority_purpose,
                    requested_query_context_ref=requested_query_context_ref,
                ).model_dump(mode="json")
            )
            if admitted.advisory_events != event_rows:
                raise ValueError("epoch_adjudication_owner_event_denominator_mismatch")
            owners = admitted.owner_dispositions
            if owners and self._owner_evidence is None:
                raise ValueError("epoch_adjudication_independent_owner_reader_missing")
            for row in owners:
                if self._owner_evidence is None:
                    raise ValueError("epoch_adjudication_independent_owner_reader_missing")
                verified = self._owner_evidence.resolve_admitted_owner_disposition(
                    owner_evidence_ref=row.owner_evidence_ref,
                    authority_purpose=authority_purpose,
                    requested_query_context_ref=requested_query_context_ref,
                )
                if (
                    cascade.OwnerAdjudicatedTargetDisposition.model_validate(
                        verified.model_dump(mode="json")
                    )
                    != row
                ):
                    raise ValueError("epoch_adjudication_independent_owner_binding_mismatch")
                evidence = self._artifacts.get_bytes(row.owner_evidence_ref)
                manifest = self._artifacts.get_manifest(row.owner_evidence_ref)
                if (
                    not self._artifacts.verify(row.owner_evidence_ref).ok
                    or cascade._raw_hash(evidence) != row.owner_evidence_content_hash
                    or row.owner_evidence_content_hash != str(row.owner_evidence_ref.artifact_id)
                    or manifest.kind != row.owner_evidence_ref.kind
                    or manifest.media_type != row.owner_evidence_ref.media_type
                    or row.authority_purpose != authority_purpose
                ):
                    raise ValueError("epoch_adjudication_owner_evidence_mismatch")
        # This existing consumer validates graph reachability, mixed outcomes and
        # missing owners; a monitor severity never chooses an owner action.
        cascade.resolve_owner_target_dispositions(
            advisory_events=event_rows,
            owner_dispositions=owners,
            dependency_graph=dependencies.dependency_graph,
        )
        payload = {"advisory_events": event_rows, "owner_dispositions": owners}
        return cascade.EpochPerturbationAdjudicationReceipt(
            **payload,
            predicate_class="independently_reconciled",
            denominator_ref=cascade._semantic_hash(
                "polisyos.epoch.perturbation-adjudication-denominator.v1", payload
            ),
        )


class EpochTransitionProductionBridge:
    """Invoke the canonical producer before first admission of a requested ref."""

    def __init__(
        self,
        *,
        source_resolver: CanonicalEpochTransitionSourceResolver,
        producer_factory: Callable[
            [ResolvedEpochTransitionSource], cascade.EpochValidityTransitionProducer
        ],
    ) -> None:
        self._sources = source_resolver
        self._producer_factory = producer_factory

    def produce_for_requested_transition(
        self,
        *,
        transition_artifact_ref: ArtifactRef,
        requested_query_context_ref: Digest,
        authority_purpose: str,
    ) -> cascade.PersistedEpochValidityTransition | cascade.EpochTransitionSigningNonReceipt:
        """Treat the request ref as an expected output, never as producer authority."""

        try:
            source = self._sources.resolve_transition_source(
                requested_query_context_ref=requested_query_context_ref,
                authority_purpose=authority_purpose,
            )
            producer = self._producer_factory(source)
            result = producer.produce_and_persist(
                previous_epoch_ref=source.previous_epoch_manifest_ref,
                current_epoch_receipt_ref=source.current_epoch_production_receipt_ref,
                requested_query_context_ref=requested_query_context_ref,
                authority_purpose=authority_purpose,
            )
            if isinstance(result, cascade.EpochTransitionSigningNonReceipt):
                return result
            if result.transition_artifact_ref != transition_artifact_ref:
                raise ValueError("epoch_transition_requested_output_mismatch")
            return result
        except KeyError, OSError, RuntimeError, TypeError, ValueError:
            return cascade.EpochTransitionSigningNonReceipt(
                status="not_established",
                code="epoch_transition_exact_evidence_unavailable",
                predicate_class="not_established",
            )
