"""Test-owned, purpose-scoped admission and signing for the managed source scenario."""

from __future__ import annotations

import hashlib
import inspect
import json
import marshal
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING

from polisyos.core import FileSystemSignedArtifactEvidenceRepository, artifacts, security
from polisyos.core.canon import from_canonical_bytes, to_canonical_bytes
from polisyos.core.contracts.epoch import load_verified_epoch_statement
from polisyos.runtime.quality import epoch_certificate_issuance as issuance
from polisyos.runtime.quality.epoch_deployment import (
    EpochDeploymentConfig,
    EpochSigningProfileAdmissionStatement,
    EpochTransitionSigningProfile,
    EpochTrustedIssuerConfig,
    build_epoch_deployment,
)
from polisyos.runtime.quality.semantic_epoch import (
    SemanticEpochManifest,
    SemanticEpochProductionReceipt,
)
from polisyos.scientist.validation.epoch_certificate_issuance import (
    DecisionPacketInvocationRecord,
    EpochCertificateIssuanceNonReceipt,
)
from tests._helpers.semantic_epoch_native import NativeEpochFixtureCustodian

if TYPE_CHECKING:
    from polisyos.core.contracts.chronology import PersistedSignedArtifactEvidence
    from polisyos.runtime.quality.semantic_epoch_store import FileSemanticEpochHistoryRepository

_PURPOSE = "decision_validity_epoch_transition"


@dataclass(frozen=True, slots=True)
class ManagedSourceTestSigner:
    """A private transition signer and a separately rooted local profile issuer."""

    store: artifacts.FileSystemCAS
    profile_ref: artifacts.ArtifactRef
    admission_owner: NativeEpochFixtureCustodian
    transition_owner: NativeEpochFixtureCustodian

    @classmethod
    def create(cls, store: artifacts.FileSystemCAS, root: Path) -> ManagedSourceTestSigner:
        issuer = NativeEpochFixtureCustodian.create(store, root / "local-profile-owner")
        transition = NativeEpochFixtureCustodian.create(store, root / "local-transition-owner")
        profile = EpochTransitionSigningProfile(
            signer_key_ids=(transition.signer.key_id,),
            authority_purpose=_PURPOSE,
        )
        ref = store.put_bytes(
            security.canonical_statement_bytes(profile),
            artifacts.ArtifactWriteOptions(
                kind="epoch.transition_signing_profile", media_type="application/octet-stream"
            ),
        )
        return cls(store, ref, issuer, transition)

    def enroll(
        self, config: EpochDeploymentConfig, *, requested_query_context_ref: str
    ) -> EpochDeploymentConfig:
        """Enroll one exact local source query through the actual signed profile contract."""
        statement = EpochSigningProfileAdmissionStatement(
            signing_profile_ref=self.profile_ref,
            signing_profile_content_hash=str(self.profile_ref.artifact_id),
            authority_purpose=_PURPOSE,
            requested_query_context_ref=requested_query_context_ref,
        )
        evidence = FileSystemSignedArtifactEvidenceRepository(self.store).persist_signed(
            blob_bytes=security.canonical_statement_bytes(statement),
            write_options=artifacts.ArtifactWriteOptions(
                kind="epoch.signing_profile_admission", media_type="application/octet-stream"
            ),
            signer=self.admission_owner.signer,
            signing_profile_ref=self.profile_ref,
            signer_provenance_ref=self.admission_owner.owner_ref,
        )
        keys = (
            EpochTrustedIssuerConfig(
                identity="local-managed-source-profile-owner",
                public_key_path=self.admission_owner.public_key_path,
                roles=("signing_profile_admission",),
            ),
            EpochTrustedIssuerConfig(
                identity="local-managed-source-transition-owner",
                public_key_path=self.transition_owner.public_key_path,
                roles=("transition_signature",),
            ),
        )
        return config.model_copy(
            update={
                "trusted_issuers": tuple(dict.fromkeys((*config.trusted_issuers, *keys))),
                "signing_profile_admission_refs": (
                    *config.signing_profile_admission_refs,
                    evidence.evidence_record_ref,
                ),
            }
        )

    def transition_signer(self, config: EpochDeploymentConfig) -> AppointedManagedSourceTestSigner:
        """Give the actual producer a signer bound to one enrolled trust configuration."""
        return AppointedManagedSourceTestSigner(self, config)


@dataclass(frozen=True, slots=True)
class AppointedManagedSourceTestSigner:
    """Independently admit a query before signing the actual canonical bytes."""

    issuer: ManagedSourceTestSigner
    config: EpochDeploymentConfig

    def sign_transition(
        self,
        *,
        transition_bytes: bytes,
        write_options: artifacts.ArtifactWriteOptions,
        authority_purpose: str,
        requested_query_context_ref: str,
    ) -> PersistedSignedArtifactEvidence:
        """Sign only a transition covered by the independently admitted exact profile."""
        deployment = build_epoch_deployment(self.config)
        with deployment.composition_scope(runtime_artifact_store=self.issuer.store):
            deployment.resolve_admitted_signing_profile(
                signing_profile_ref=self.issuer.profile_ref,
                authority_purpose=authority_purpose,
                requested_query_context_ref=requested_query_context_ref,
            )
        return FileSystemSignedArtifactEvidenceRepository(self.issuer.store).persist_signed(
            blob_bytes=transition_bytes,
            write_options=write_options,
            signer=self.issuer.transition_owner.signer,
            signing_profile_ref=self.issuer.profile_ref,
            signer_provenance_ref=self.issuer.transition_owner.owner_ref,
        )


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class ManagedSourceTestIssuanceInputs:
    """Read the actual one-node invocation and exact local CAP-derived input.

    This checker is the test deployment's independently configured port for a
    Python-only, no-tool decision-packet invocation. Its source basis is the
    already-produced native history and the source bytes supplied to that node.
    """

    def __init__(
        self,
        store: artifacts.FileSystemCAS,
        *,
        history: FileSemanticEpochHistoryRepository,
        semantic_manifest_ref: artifacts.ArtifactRef,
        source: artifacts.ArtifactRef,
        expected_source_sha256: str,
        run_id: str,
    ) -> None:
        self._store = store
        self._history = history
        self._manifest_ref = semantic_manifest_ref
        self._source = source
        self._expected_source_sha256 = expected_source_sha256
        self._run_id = run_id
        self.verifier_provenance_ref = store.put_bytes(
            Path(__file__).read_bytes(),
            artifacts.ArtifactWriteOptions(
                kind="test.managed_source_issuance_verifier", media_type="text/x-python"
            ),
            return_selected_profile=True,
        )
        environment = {
            "python": sys.version,
            "python_executable_sha256": _sha256(Path(sys.executable).resolve().read_bytes()),
            "locked_tree_sha256": _sha256(
                (Path(__file__).resolve().parents[2] / "uv.lock").read_bytes()
            ),
            "installed_distributions": sorted(
                (str(row.metadata["Name"]), row.version) for row in metadata.distributions()
            ),
        }
        self._environment_ref = self._persist(
            environment, "test.managed_source_execution_environment"
        )
        self._environment_profile_ref = self._persist(
            {
                "run_id": run_id,
                "tool_mode": "no_external_tools",
                "environment_ref": self._environment_ref.model_dump(mode="json"),
            },
            "test.managed_source_execution_profile",
        )

    def _persist(self, record: dict, kind: str) -> artifacts.ArtifactRef:
        return self._store.put_bytes(
            to_canonical_bytes(record),
            artifacts.ArtifactWriteOptions(kind=kind, media_type="application/json"),
            return_selected_profile=True,
        )

    def _basis(
        self, refs: tuple[artifacts.ArtifactRef, ...]
    ) -> tuple[SemanticEpochManifest, artifacts.ArtifactRef]:
        assert self._source in refs
        assert all(self._store.verify(ref).ok for ref in refs)
        assert _sha256(self._store.get_bytes(self._source)) == self._expected_source_sha256
        manifest = SemanticEpochManifest.model_validate(
            load_verified_epoch_statement(
                store=self._store, ref=self._manifest_ref, expected_kind="epoch.semantic_manifest"
            )
        )
        history = self._history.resolve_scope_history(
            scope=manifest.scope_identity, authority_purpose=_PURPOSE
        )
        assert any(row.manifest_ref == self._manifest_ref for row in history.entries)
        admission = self._persist(
            {
                "observed_epoch_history": history.history_snapshot_ref.model_dump(mode="json"),
                "source_sha256": self._expected_source_sha256,
                "verified_invocation_inputs": [ref.model_dump(mode="json") for ref in refs],
            },
            "test.managed_source_issuance_admission",
        )
        return manifest, admission

    def resolve_verified_inputs(
        self,
        *,
        run_id: str,
        canonical_producer_ref: str,
        invocation_input_refs: tuple[artifacts.ArtifactRef, ...],
    ) -> issuance.EpochCertificateIssuanceInputs | EpochCertificateIssuanceNonReceipt:
        """Return input evidence only for the one pinned local invocation."""
        if run_id != self._run_id or canonical_producer_ref != issuance._PRODUCER:
            return EpochCertificateIssuanceNonReceipt()
        manifest, admission = self._basis(invocation_input_refs)
        return issuance.EpochCertificateIssuanceInputs(
            run_id=run_id,
            canonical_producer_ref=issuance._PRODUCER,
            epoch_manifest_ref=self._manifest_ref,
            input_certificate_refs=invocation_input_refs,
            native_coordinate_refs=(manifest.valid_effect_coordinate_ref,),
            rule_schema_profile_refs=(str(self._environment_profile_ref.artifact_id),),
            requested_query_context_ref=manifest.requested_query_context_ref,
            authority_purpose=_PURPOSE,
            admission_evidence_ref=admission,
            verifier_provenance_ref=self.verifier_provenance_ref,
        )

    def resolve_admitted_execution_closure(
        self, *, invocation_ref: artifacts.ArtifactRef, invocation_content_hash: str
    ) -> issuance.AdmittedDecisionPacketExecutionClosure:
        """Recompute the invocation's complete selected inputs and code references."""
        raw = self._store.get_bytes(invocation_ref)
        assert f"sha256:{_sha256(raw)}" == invocation_content_hash
        assert self._store.verify(invocation_ref).ok
        invocation = DecisionPacketInvocationRecord.model_validate(from_canonical_bytes(raw))
        invoked_run = from_canonical_bytes(self._store.get_bytes(invocation.run_manifest_ref))
        assert invoked_run["run_id"] == self._run_id
        assert invocation.canonical_producer_ref == issuance._PRODUCER
        from polisyos.scientist.nodes.builtins.decide.decision_packet.builder import (
            BuildDecisionPacketNode,
        )

        source_file = inspect.getsourcefile(BuildDecisionPacketNode)
        assert source_file is not None
        assert (
            self._store.get_bytes(invocation.implementation_ref) == Path(source_file).read_bytes()
        )
        assert self._store.get_bytes(invocation.loaded_code_ref) == marshal.dumps(
            BuildDecisionPacketNode.execute.__code__
        )
        code_refs = (invocation.implementation_ref, invocation.loaded_code_ref)
        assert all(self._store.verify(ref).ok for ref in code_refs)
        assert self._store.verify(invocation.node_spec_ref).ok
        manifest, admission = self._basis(invocation.input_refs)
        return issuance.AdmittedDecisionPacketExecutionClosure(
            invocation_ref=invocation_ref,
            invocation_content_hash=invocation_content_hash,
            epoch_manifest_ref=self._manifest_ref,
            authority_purpose=_PURPOSE,
            requested_query_context_ref=manifest.requested_query_context_ref,
            input_certificate_refs=invocation.input_refs,
            code_source_refs=code_refs,
            tool_source_refs=(),
            environment_manifest_ref=self._environment_ref,
            environment_profile_ref=self._environment_profile_ref,
            admission_evidence_ref=admission,
            verifier_provenance_ref=self.verifier_provenance_ref,
        )


@dataclass(frozen=True, slots=True)
class ManagedSourceIssuedDecision:
    """The canonical local decision produced from the first owned source cut."""

    store: artifacts.FileSystemCAS
    history: FileSemanticEpochHistoryRepository
    packet_ref: artifacts.ArtifactRef
    historical_cutoff: datetime
    root: Path

    def verify_signed_change(
        self,
        *,
        signer: ManagedSourceTestSigner,
        config: EpochDeploymentConfig,
        next_query_context_ref: str,
    ) -> artifacts.ArtifactRef:
        """Produce an actual native transition and read its effect through a fresh owner."""
        import pytest

        from polisyos.core.contracts.decision_validity import DecisionValidityStatus
        from polisyos.core.security import get_current_cell_id, get_current_tenant_id_or_none
        from polisyos.runtime.quality import epoch_validity_cascade as cascade
        from polisyos.runtime.quality.epoch_source_boundary import _DENOMINATOR_KIND
        from polisyos.runtime.quality.epoch_transition_inputs import (
            CanonicalEpochDependencyDenominatorProvider,
            CanonicalEpochPerturbationAdjudicationProvider,
            CanonicalEpochTransitionSourceResolver,
            NativeEpochSemanticBasisDeltaProvider,
        )
        from polisyos.runtime.quality.epoch_transition_origin import FileEpochTransitionOriginOwner
        from polisyos.runtime.quality.epoch_transition_verification import (
            configure_epoch_decision_validity_owner,
        )
        from polisyos.scientist.validation.decision_validity import DecisionValidityService

        source_resolver = CanonicalEpochTransitionSourceResolver(
            artifacts=self.store, history=self.history
        )
        source = source_resolver.resolve_transition_source(
            requested_query_context_ref=next_query_context_ref, authority_purpose=_PURPOSE
        )
        fresh_issuance = issuance.DecisionPacketEpochIssuanceOwner.for_store(
            store=self.store, history=self.history
        )
        (emitted,) = fresh_issuance.enumerate_registered_issuances()
        assert emitted.binding.certificate_ref == self.packet_ref
        assert emitted.binding.epoch_ref == source.previous_epoch_ref
        dependencies = CanonicalEpochDependencyDenominatorProvider(
            issuance_owner=fresh_issuance, source=source
        )
        adjudications = CanonicalEpochPerturbationAdjudicationProvider(
            artifacts=self.store,
            dependency_inventory=dependencies,
            native_basis=NativeEpochSemanticBasisDeltaProvider(
                artifacts=self.store,
                source_resolver=source_resolver,
                dependency_inventory=dependencies,
            ),
        )
        vector = adjudications.resolve_complete_owner_adjudications(
            authority_purpose=_PURPOSE, requested_query_context_ref=next_query_context_ref
        )
        (event,) = vector.advisory_events
        assert event.source_class == "semantic_basis_change"
        assert event.target_ref == emitted.preparation.issuance_basis_ref
        assert not vector.owner_dispositions

        repository = FileSystemSignedArtifactEvidenceRepository(self.store)
        origin_root = self.store.root / "local-source-transition-origins"
        deployment = build_epoch_deployment(config)
        origins = FileEpochTransitionOriginOwner(
            root=origin_root,
            artifacts=self.store,
            signed_artifacts=repository,
            signing_profiles=deployment,
        )
        producer = cascade.EpochValidityTransitionProducer(
            dependency_inventory=dependencies,
            adjudications=adjudications,
            epoch_history=cascade.FileSemanticEpochTransitionHistoryAdapter(
                artifacts=self.store, history=self.history
            ),
            signed_artifacts=repository,
            signing_authority=signer.transition_signer(config),
            origins=origins,
        )
        with deployment.composition_scope(runtime_artifact_store=self.store):
            transition = producer.produce_and_persist(
                previous_epoch_ref=source.previous_epoch_manifest_ref,
                current_epoch_receipt_ref=source.current_epoch_production_receipt_ref,
                requested_query_context_ref=next_query_context_ref,
                authority_purpose=_PURPOSE,
            )
        assert isinstance(transition, cascade.PersistedEpochValidityTransition), transition
        revoked = build_epoch_deployment(
            config.model_copy(
                update={
                    "revoked_key_ids": (
                        *config.revoked_key_ids,
                        signer.transition_owner.signer.key_id,
                    )
                }
            )
        )
        rejected_origins = FileEpochTransitionOriginOwner(
            root=origin_root,
            artifacts=self.store,
            signed_artifacts=repository,
            signing_profiles=revoked,
        )
        decision_owner = DecisionValidityService(self.store)
        configure_epoch_decision_validity_owner(owner=decision_owner, origins=rejected_origins)
        with (
            revoked.composition_scope(runtime_artifact_store=self.store),
            pytest.raises(ValueError, match="signature_unverified"),
        ):
            decision_owner.admit_epoch_validity_batch(
                transition_artifact_ref=transition.transition_artifact_ref,
                requested_query_context_ref=next_query_context_ref,
            )

        with deployment.composition_scope(runtime_artifact_store=self.store):
            configure_epoch_decision_validity_owner(owner=decision_owner, origins=origins)
            decision_owner.admit_epoch_validity_batch(
                transition_artifact_ref=transition.transition_artifact_ref,
                requested_query_context_ref=next_query_context_ref,
            )
            fresh_reader = DecisionValidityService(self.store)
            verification = configure_epoch_decision_validity_owner(
                owner=fresh_reader, origins=origins
            )
            receipt = verification.verify(
                transition_artifact_ref=transition.transition_artifact_ref,
                requested_query_context_ref=next_query_context_ref,
                expected_authority_purpose=_PURPOSE,
            )
            assert (
                fresh_reader.read_completed_epoch_transition_status(
                    decision_packet_ref=self.packet_ref, receipt=receipt
                )
                == DecisionValidityStatus.REVIEW_REQUIRED
            )

            readback = verification.read_staleness_transition(
                decision_packet_ref=self.packet_ref,
                transition_artifact_ref=transition.transition_artifact_ref,
                requested_query_context_ref=next_query_context_ref,
            )
            assert readback is not None
            assert readback.status == DecisionValidityStatus.REVIEW_REQUIRED
            assert readback.transition.current_epoch_ref == source.current_epoch_ref
            assert readback.transition.previous_epoch_ref == source.previous_epoch_ref
            old = verification.read_staleness_transition(
                decision_packet_ref=self.packet_ref,
                transition_artifact_ref=transition.transition_artifact_ref,
                requested_query_context_ref=next_query_context_ref,
                tx_at=self.historical_cutoff,
            )
            assert old is None

            production_ref = source.current_epoch_production_receipt_ref
            production_bytes = self.store.get_bytes(production_ref)
            production = SemanticEpochProductionReceipt.model_validate(
                load_verified_epoch_statement(
                    store=self.store,
                    ref=production_ref,
                    expected_kind="epoch.production_receipt",
                    expected_media_type="application/vnd.polisyos.epoch-production-receipt+json",
                )
            )
            (denominator_ref,) = (
                ref
                for ref in production.owner_denominator_receipt_refs
                if ref.kind == _DENOMINATOR_KIND
            )
            denominator_blob, _ = self.store._paths(denominator_ref.artifact_id)
            held_blob = denominator_blob.with_suffix(".held")
            denominator_blob.rename(held_blob)
            try:
                assert self.store.get_bytes(production_ref) == production_bytes
                with pytest.raises(ValueError, match="signature_unverified") as denied:
                    verification.verify(
                        transition_artifact_ref=transition.transition_artifact_ref,
                        requested_query_context_ref=next_query_context_ref,
                        expected_authority_purpose=_PURPOSE,
                    )
                assert str(denied.value.__cause__) == (
                    "epoch_transition_source_denominator_not_established"
                )
                assert (
                    verification.read_staleness_transition(
                        decision_packet_ref=self.packet_ref,
                        transition_artifact_ref=transition.transition_artifact_ref,
                        requested_query_context_ref=next_query_context_ref,
                    )
                    is None
                )
            finally:
                held_blob.rename(denominator_blob)

        result = {
            "tenant_id": get_current_tenant_id_or_none(),
            "cell_id": get_current_cell_id(),
            "case": "actual-node-run",
            "decision_packet_ref": self.packet_ref.model_dump(mode="json"),
            "requested_query_context_ref": next_query_context_ref,
            "source_production_receipt_ref": source.current_epoch_production_receipt_ref.model_dump(
                mode="json"
            ),
            "previous_epoch_ref": source.previous_epoch_ref,
            "current_epoch_ref": source.current_epoch_ref,
            "transition_ref": transition.transition_artifact_ref.model_dump(mode="json"),
            "signed_evidence_ref": transition.signed_artifact_evidence_ref.model_dump(mode="json"),
            "transition_state": readback.status.value,
            "historical_state_cutoff": self.historical_cutoff.isoformat(),
            "historical_cutoff_has_future_transition": old is not None,
            "missing_denominator_status": "epoch_transition_source_denominator_not_established",
        }
        (self.root / "native-transition-readback.json").write_text(
            json.dumps(result, indent=2) + "\n", encoding="utf-8"
        )
        (self.root / "epoch-deployment-public.json").write_text(
            config.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
        return transition.transition_artifact_ref


def issue_and_check_source_epoch(
    store: artifacts.FileSystemCAS,
    root: Path,
    history: FileSemanticEpochHistoryRepository,
    *,
    epoch_manifest_ref: artifacts.ArtifactRef,
    source_bytes: bytes,
    source_sha256: str,
) -> ManagedSourceIssuedDecision:
    """Run the real packet producer with a rechecked local source and retain its issuance."""
    import logging

    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.scientist.nodes.builtins.decide.decision_packet.builder import (
        BuildDecisionPacketNode,
    )
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.workflows.builder import build_execution_context

    assert _sha256(source_bytes) == source_sha256.removeprefix("sha256:")
    source = store.put_bytes(
        source_bytes,
        artifacts.ArtifactWriteOptions(kind="test.managed_source_input", media_type="text/html"),
        return_selected_profile=True,
    )
    resolver = ManagedSourceTestIssuanceInputs(
        store,
        history=history,
        semantic_manifest_ref=epoch_manifest_ref,
        source=source,
        expected_source_sha256=source_sha256.removeprefix("sha256:"),
        run_id="actual-node-run",
    )
    issuer = issuance.DecisionPacketEpochIssuanceOwner.for_store(
        store=store, history=history, input_resolver=resolver
    )
    ctx = build_execution_context(
        store,
        build_default_registry_bundle(store).bundle_ref,
        run_id="actual-node-run",
        logger=logging.getLogger(__name__),
        epoch_certificate_issuance_owner=issuer,
    )
    outcome = BuildDecisionPacketNode().execute(
        ctx,
        ExperimentState(
            run_id=ctx.run.run_manifest.run_id,
            inputs={"source": source},
            params={"fail_on_naked_claims": False},
        ),
    )
    assert outcome.status == "ok"
    (record,) = issuer.enumerate_registered_issuances()
    packet = record.binding.certificate_ref
    assert outcome.state.artifacts_index["decision_packet_ref"].model_dump() == packet.model_dump()
    assert record.epoch_manifest_ref == epoch_manifest_ref
    ctx.run.add_output(packet)
    ctx.run.finalize(status="completed")
    return ManagedSourceIssuedDecision(store, history, packet, datetime.now(UTC), root)
