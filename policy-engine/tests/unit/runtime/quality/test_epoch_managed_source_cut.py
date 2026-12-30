"""Require the managed source and the recipient's live grant through candidate epoch append."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import polisyos.fabric.ingestion.source_capture as source_capture
from polisyos.core.artifacts import ArtifactRef, ArtifactWriteOptions, FileSystemCAS
from polisyos.core.canon import to_canonical_bytes
from polisyos.core.contracts import chronology
from polisyos.core.contracts import epoch as epoch_contract
from polisyos.core.security import (
    AccessScope,
    get_current_access_scope_or_none,
    reset_current_access_scope,
    set_current_access_scope,
    tenant_scope,
)
from polisyos.core.security.identity import SPIFFEIdentityProvider
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.data_plane.cursor_store import CursorStore
from polisyos.fabric.data_plane.orchestrator import (
    advance_bounded_source_partition,
    build_partitioned_ingestion_plan,
)
from polisyos.fabric.docs.epoch_source_basis import (
    SQLiteSourceRightsReader,
    read_document_source_observation,
)
from polisyos.fabric.docs.library import document_representation_sha256
from polisyos.fabric.ingestion.finite_source_owner import (
    FiniteJsonlSourceOwner,
    FiniteSourceOwnerError,
)
from polisyos.fabric.ingestion.partition_capture import (
    VerifiedPartitionCapture as _CanonicalVerifiedPartitionCapture,
)
from polisyos.fabric.ingestion.partition_capture import (
    read_verified_partition_capture as _canonical_read_verified_partition_capture,
)
from polisyos.fabric.ingestion.partition_capture import (
    require_current_partition_capture as _canonical_require_current_partition_capture,
)
from polisyos.fabric.ingestion.source_capture import (
    VerifiedPartitionCapture,
    read_verified_partition_capture,
    require_current_partition_capture,
)
from polisyos.fabric.ingestion.source_progress import FiniteSourceProgressReader
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceAccessRefusal,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
    SourceUseRevocation,
)
from polisyos.fabric.storage.tenant_cas import TenantSidecarScope, tenant_scoped_cas_root
from polisyos.ir.connectors import DataVersion, VersionStrategy
from polisyos.ir.world.ids import doc_source_id
from polisyos.runtime.quality import chronology_qualification
from polisyos.runtime.quality import semantic_epoch as epoch
from polisyos.runtime.quality.epoch_deployment import (
    EpochDeploymentConfig,
    EpochTrustedIssuerConfig,
)
from polisyos.runtime.quality.epoch_source_boundary import (
    FabricSourceCandidateRefusalError,
    FabricSourceCutBinding,
    FabricSourceCutEpochBoundaryAdapter,
    FabricSourceCutMemberBinding,
    ManagedFabricSourceCutEpochBoundaryAdapter,
    build_deployed_managed_source_epoch_service,
    persist_fabric_source_cut_binding,
)
from polisyos.runtime.quality.semantic_epoch_qualification import (
    build_semantic_epoch_native_deployment,
)
from polisyos.runtime.quality.semantic_epoch_store import FileSemanticEpochHistoryRepository
from tests._helpers.managed_source_epoch import (
    ManagedSourceTestSigner,
    issue_and_check_source_epoch,
)
from tests._helpers.semantic_epoch_native import (
    NativeEpochFixtureCustodian,
    sign_native_epoch_scenario,
)
from tests._helpers.source_progress import finite_source_reader
from tests.unit.runtime.http.test_organization_authority import _loopback_jwks
from tests.unit.runtime.quality.test_epoch_source_boundary import (
    _TENANT,
    _URL,
    _capture,
    _query,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path
    from typing import Literal

    from polisyos.runtime.quality.epoch_deployment import EpochDeployment
    from polisyos.runtime.quality.epoch_source_boundary import _ReconciledSourceCut

_CELL = "018f47a0-0000-7000-8000-000000000001"
_PURPOSE = "candidate_simulation"
_AUDIENCE = "managed-source-epoch-fixture"
_PUBLISHER = f"spiffe://fixture.policyos.test/cell/{_CELL}/svc/source-publisher"
_CAPTURER = f"spiffe://fixture.policyos.test/cell/{_CELL}/svc/source-capture"
_LEGAL_PROFILE = "owner-approved-epoch-fixture"


@contextmanager
def _actor(scope: AccessScope) -> Iterator[None]:
    token = set_current_access_scope(scope)
    try:
        yield
    finally:
        reset_current_access_scope(token)


def _authenticated_local_readers(now: datetime) -> tuple[AccessScope, AccessScope]:
    """Verify both local test readers against their issuer's HTTP JWKS."""
    key = Ed25519PrivateKey.generate()
    kid = "local-oidc-0"
    with _loopback_jwks((key,)) as (issuer,):
        provider = SPIFFEIdentityProvider(
            keycloak_issuer_url=issuer,
            keycloak_jwks_uri=f"{issuer}/jwks",
            expected_audience=_AUDIENCE,
            allowed_jwt_kids=frozenset({kid}),
        )

        def verified(subject: str) -> AccessScope:
            claims = {
                "sub": subject,
                "tenant_id": _TENANT,
                "cell_id": _CELL,
                "iss": issuer,
                "aud": _AUDIENCE,
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=5)).timestamp()),
                "jti": f"local-issued-{subject}",
            }
            token = jwt.encode(claims, key, algorithm="EdDSA", headers={"kid": kid})
            return AccessScope.from_user_claims(
                provider.extract_user_claims(token, expected_cell_id=_CELL)
            )

        return verified("selected-reader"), verified("different-reader")


def _owner(
    root: Path, row: dict[str, str | int]
) -> tuple[FiniteJsonlSourceOwner, ConnectionConfig]:
    """Use a separate schema template while the real source starts empty."""
    root.mkdir()
    template = root.parent / "contract-template"
    configured = finite_source_reader(
        template,
        connector_id="owned_documents",
        dataset_id="observations",
        schema_id="test.managed_source_observations",
        snapshots=[("1", [row])],
        transport_path=template / "events.jsonl",
        version_strategy=VersionStrategy.REVISION,
    )
    source = configured.source_contract
    contract = source.model_copy(
        update={
            "source": source.source.model_copy(update={"profile_id": "owned_finite_jsonl"}),
            "replay": source.replay.model_copy(update={"fixture_ref": "history.json"}),
        }
    )
    extension = configured.extension.model_copy(
        update={
            "source_contract_content_hash": contract.content_hash,
            "transport_fixture_ref": "events.jsonl",
        }
    )
    return (
        FiniteJsonlSourceOwner(
            FiniteSourceProgressReader(root, contract, extension),
            tenant_id=_TENANT,
            cell_id=_CELL,
            publisher_spiffe_id=_PUBLISHER,
            capture_spiffe_id=_CAPTURER,
        ),
        ConnectionConfig(url=(root / "events.jsonl").as_uri()),
    )


def _delay_head_selection(patch: pytest.MonkeyPatch, *, expires_at: datetime) -> list[datetime]:
    """Let the real grant expire while the actual head scratch file is staged."""
    native_mkstemp = tempfile.mkstemp
    native_fsync = os.fsync
    head_files: set[int] = set()
    at_fsync: list[datetime] = []

    def track_head_file(*args: object, **kwargs: object) -> tuple[int, str]:
        fd, name = native_mkstemp(*args, **kwargs)
        if kwargs.get("prefix") == "epoch-heads-":
            head_files.add(fd)
        return fd, name

    def fsync_until_grant_expires(fd: int) -> None:
        native_fsync(fd)
        if fd in head_files:
            head_files.remove(fd)
            observed = datetime.now(UTC)
            at_fsync.append(observed)
            assert observed < expires_at
            time.sleep((expires_at - observed).total_seconds() + 0.05)

    patch.setattr(tempfile, "mkstemp", track_head_file)
    patch.setattr(os, "fsync", fsync_until_grant_expires)
    return at_fsync


@pytest.mark.parametrize(
    "mode",
    [
        "live",
        "expiry",
        "prepare-expiry",
        "decision-validity",
        pytest.param("decision-validity-http", marks=pytest.mark.integration),
    ],
)
def test_managed_source_cut_appends_only_during_live_same_cut(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: Literal[
        "live", "expiry", "prepare-expiry", "decision-validity", "decision-validity-http"
    ],
) -> None:
    root = tmp_path.resolve()
    assert source_capture.FiniteSourceOwnerError is FiniteSourceOwnerError
    assert not hasattr(source_capture, "FiniteJsonlSourceOwner")
    assert not hasattr(source_capture.FiniteSourceReadPort, "publish_event")
    assert VerifiedPartitionCapture is _CanonicalVerifiedPartitionCapture
    assert read_verified_partition_capture is _canonical_read_verified_partition_capture
    assert require_current_partition_capture is _canonical_require_current_partition_capture
    decision_validity = mode in ("decision-validity", "decision-validity-http")
    purpose = "decision_validity_epoch_transition" if decision_validity else _PURPOSE
    now = datetime.now(UTC)
    user, other_user = _authenticated_local_readers(now)
    recipient = SourceRecipient(tenant_id=_TENANT, cell_id=_CELL, subject=user.user_sub)
    holder = SourceHolder(
        issuer_id="managed-source-fixture-holder", tenant_id=_TENANT, cell_id=_CELL
    )
    holder_key = Ed25519PrivateKey.generate()
    holder_keys = {holder: holder_key.public_key().public_bytes_raw()}
    rights_path = root / "rights.sqlite"
    rights = SourceRightsJournal(rights_path, holder_keys=holder_keys)
    publisher = AccessScope.for_service(tenant_id=_TENANT, cell_id=_CELL, spiffe_id=_PUBLISHER)
    capturer = AccessScope.for_service(tenant_id=_TENANT, cell_id=_CELL, spiffe_id=_CAPTURER)
    artifacts = FileSystemCAS(root / "epoch")
    if decision_validity:
        artifacts = artifacts.for_tenant(_TENANT, _CELL)
    documents = FileSystemCAS(root / "documents").for_tenant(_TENANT, _CELL)
    retention = FileSystemCAS(root / "recipient-retention").for_tenant(_TENANT, _CELL)
    frontier_root = root / "frontier"
    scoped_frontier = tenant_scoped_cas_root(frontier_root, _TENANT)
    frontier = FileSystemCAS(scoped_frontier)
    frontier_scope = TenantSidecarScope.for_base_root(frontier_root, _TENANT, cell_id=_CELL)
    cursors = CursorStore(frontier, index_root=frontier_scope.cursor_index_root)
    history = FileSemanticEpochHistoryRepository(root=root / "history", artifacts=artifacts)
    custodian = NativeEpochFixtureCustodian.create(artifacts, root / "chronology")

    with tenant_scope(None, tenant_id=_TENANT, cell_id=_CELL):
        original_bytes = b"<p>12 days</p>"
        first_document = _capture(documents, root / "facts", raw=original_bytes, visible=now)
        source_id = doc_source_id(canonical_url=_URL, official_id=None)
        request = SourceUseRequest(
            grant_id="managed-source-prior",
            source_id=source_id,
            source_sha256=document_representation_sha256(first_document),
            purpose=purpose,
            audience=_AUDIENCE,
            window=SourceDateWindow(start=now.date(), end=now.date()),
        )
        grant = SourceUseGrant(
            **request.model_dump(mode="python"),
            holder=holder,
            recipient=recipient,
            effects=("read", "store", "derive"),
            rights_revision=1,
            legal_profile=_LEGAL_PROFILE,
            storage_profile="native-retention",
            issued_at=now,
            effective_at=now,
            expires_at=now
            + (
                timedelta(minutes=10)
                if mode == "live" or decision_validity
                else timedelta(minutes=2)
            ),
        )
        event = rights.issue(
            SignedSourceUseGrant(
                grant=grant, signature=holder_key.sign(grant.signature_payload()).hex()
            )
        )
        with _actor(user):
            with rights.admit(user, request, ("read",)) as head:
                observation = read_document_source_observation(
                    documents, first_document, source_id=source_id
                )
                admitted_bytes = documents.get_bytes(observation.raw_ref)
                assert admitted_bytes == original_bytes
                assert head.grant_event_sha256 == event
            with rights.admit(user, request, ("store",)):
                retained = retention.put_bytes(
                    admitted_bytes,
                    ArtifactWriteOptions(
                        kind="test.owned-source-retention", media_type="text/html"
                    ),
                    return_selected_profile=True,
                )
            rights.bind_artifacts(user, request, (retained,))
            binding_for_retention = rights.source_binding_for_ref(retained)
            assert binding_for_retention is not None
            assert binding_for_retention.grant_event_sha256 == event
            assert binding_for_retention.source_sha256 == request.source_sha256
            assert retention.get_bytes(retained) == original_bytes

        first_row = {
            "event_id": source_id,
            "source_version": "1",
            "representation_bytes_sha256": observation.raw_sha256,
        }
        owner, connection = _owner(root / "managed-source", first_row)
        with _actor(publisher):
            selected_source_hash = owner.publish_event(
                expected_history_sha256=None,
                version=DataVersion(strategy=VersionStrategy.REVISION, value="1", timestamp=now),
                row=first_row,
            )
        plan = build_partitioned_ingestion_plan(
            plan_id="managed-epoch-source",
            connector_id="owned_documents",
            dataset_id="observations",
            partition_key="default",
            tenant_id=_TENANT,
            partitions=[{"partition_id": "source"}],
        )
        with (
            _actor(capturer),
            owner.hold_current_generation(
                expected_history_sha256=selected_source_hash, connection=connection
            ),
        ):
            first_commit = advance_bounded_source_partition(
                plan=plan,
                source_reader=owner.reader,
                connection_config=connection,
                cas_root=frontier_root,
                expected_prior_ref=None,
            )
            first_receipt = cursors.load_partition_commit(first_commit)

        capture_scope = first_receipt.attempt.capture_scope_sha256
        identity = epoch.build_epoch_scope_identity(
            schema_profile="fabric.finite_source_fixture.epoch_input.v1",
            identity_bytes=to_canonical_bytes(
                {
                    "tenant_id": _TENANT,
                    "cell_id": _CELL,
                    "connector_id": plan.connector_id,
                    "dataset_id": plan.dataset_id,
                    "partition_key": plan.partition_key,
                    "admission_scope": "finite_source_fixture",
                    "document_source_id": source_id,
                    "audience": _AUDIENCE,
                    "source_recipient": recipient.subject,
                    "physical_replay_scope_sha256": capture_scope,
                }
            ),
        )
        first_member = FabricSourceCutMemberBinding(
            frontier_commit_ref=first_commit,
            document_ref=first_document,
            request=request,
            grant_event_sha256=event,
        )

        def register(
            *members: FabricSourceCutMemberBinding,
        ) -> tuple[ArtifactRef, epoch.EpochBoundarySourceRegistration]:
            selected_binding = persist_fabric_source_cut_binding(
                artifacts,
                binding=FabricSourceCutBinding(
                    scope_identity=identity,
                    plan_id=plan.plan_id,
                    partition_id="source",
                    capture_scope_sha256=capture_scope,
                    connector_id=plan.connector_id,
                    dataset_id=plan.dataset_id,
                    partition_key=plan.partition_key,
                    recipient=recipient,
                    document_source_id=source_id,
                    purpose=purpose,
                    audience=_AUDIENCE,
                    members=members,
                ),
            )
            return selected_binding, epoch.EpochBoundarySourceRegistration(
                registration_id=plan.plan_id,
                owner_kind="fabric_source_cut",
                opaque_scope_binding_ref=identity.scope_identity_ref,
                owner_source_ref=str(selected_binding.artifact_id),
            )

        binding_ref, registration = register(first_member)

        def open_adapter(
            ref: ArtifactRef,
            *,
            managed: bool = False,
            installed_source: FiniteJsonlSourceOwner = owner,
            decision_validity_profile: tuple[EpochDeployment, ArtifactRef] | None = None,
        ) -> FabricSourceCutEpochBoundaryAdapter:
            selected_frontier = FileSystemCAS(scoped_frontier)
            if managed:
                return ManagedFabricSourceCutEpochBoundaryAdapter(
                    artifacts=artifacts,
                    documents=documents,
                    rights=rights,
                    frontier_artifacts=selected_frontier,
                    cursors=CursorStore(
                        selected_frontier, index_root=frontier_scope.cursor_index_root
                    ),
                    bindings={str(ref.artifact_id): ref},
                    source=installed_source,
                    capture_service=capturer,
                    connection=connection,
                    history=history,
                    audience=_AUDIENCE,
                    legal_profile=_LEGAL_PROFILE,
                    decision_validity_profile=decision_validity_profile,
                )
            return FabricSourceCutEpochBoundaryAdapter(
                artifacts=FileSystemCAS(artifacts.root),
                documents=FileSystemCAS(documents.root).for_tenant(_TENANT, _CELL),
                rights_reader=SQLiteSourceRightsReader(rights_path, holder_public_keys=holder_keys),
                frontier_artifacts=selected_frontier,
                cursors=CursorStore(selected_frontier, index_root=frontier_scope.cursor_index_root),
                bindings={str(ref.artifact_id): ref},
            )

        if mode == "live":

            class Substitute(FiniteJsonlSourceOwner):
                pass

            substitute = Substitute(
                reader=owner.reader,
                tenant_id=owner.tenant_id,
                cell_id=owner.cell_id,
                publisher_spiffe_id=owner.publisher_spiffe_id,
                capture_spiffe_id=owner.capture_spiffe_id,
            )
            assert source_capture.is_finite_source_owner(owner)
            assert not source_capture.is_finite_source_owner(
                SimpleNamespace(
                    reader=owner.reader,
                    tenant_id=owner.tenant_id,
                    cell_id=owner.cell_id,
                    capture_spiffe_id=owner.capture_spiffe_id,
                    hold_current_generation=owner.hold_current_generation,
                )
            )
            with pytest.raises(ValueError, match="installed local owners"):
                open_adapter(binding_ref, managed=True, installed_source=substitute)

        facet = artifacts.put_bytes(
            epoch_contract.canonical_epoch_bytes({"semantic_value": _LEGAL_PROFILE}),
            ArtifactWriteOptions(
                kind="epoch.semantic_facet_source.v1",
                media_type="application/vnd.polisyos.epoch+json",
                canon=epoch_contract.epoch_canon_info(),
            ),
        )
        facet_source = str(facet.artifact_id)

        def build_service(
            selected_registration: epoch.EpochBoundarySourceRegistration,
            selected_adapter: FabricSourceCutEpochBoundaryAdapter,
            *,
            deployment: EpochDeployment | None = None,
        ) -> epoch.SemanticEpochService:
            facets = epoch.build_facet_registry(
                (
                    epoch.SemanticFacetRegistration(
                        facet_id="source-legal-profile", source_binding_ref=facet_source
                    ),
                ),
            )
            provider = epoch.ArtifactSemanticFacetProvider(
                artifacts=artifacts, source_refs={facet_source: facet}
            )
            if deployment is not None:
                assert isinstance(selected_adapter, ManagedFabricSourceCutEpochBoundaryAdapter)
                return build_deployed_managed_source_epoch_service(
                    deployment=deployment,
                    owner=selected_adapter,
                    registration=selected_registration,
                    facet_registry=facets,
                    facet_provider=provider,
                )
            return epoch.SemanticEpochService(
                boundary_registry=epoch.build_boundary_registry((selected_registration,)),
                boundary_adapters={selected_adapter.owner_kind: selected_adapter},
                facet_registry=facets,
                facet_provider=provider,
                history=history,
                artifact_store=artifacts,
                qualification_consumer=chronology_qualification.QualificationConsumer.from_unallocated_policy_authority(),
                chronology_adapter=epoch.SemanticEpochQualificationAdapter.from_unallocated_policy_authority(
                    history=history, artifacts=artifacts
                ),
            )

        service = build_service(registration, open_adapter(binding_ref))
        committed_at = first_receipt.committed_at
        assert committed_at is not None
        query = _query(artifacts, identity, retrieved=now, committed=committed_at, purpose=purpose)

        with _actor(user):
            prepared = service.prepare_epoch_candidate(query=query, boundary_candidate_refs={})
            recaptured = open_adapter(binding_ref).resolve_prepared_source_cut(
                registration=registration,
                query=query,
                prepared_epoch_ref=prepared.prepared_epoch_ref,
            )
            assert [row.disposition for row in recaptured.assessments] == ["applicable"]
            config = EpochDeploymentConfig(
                evidence_cas_root=artifacts.root,
                native_epoch_history_root=root / "history",
                trusted_issuers=(
                    EpochTrustedIssuerConfig(
                        identity=custodian.issuer_identity,
                        public_key_path=custodian.public_key_path,
                        roles=custodian.issuer_roles,
                    ),
                ),
            )
            appointed = sign_native_epoch_scenario(
                SimpleNamespace(
                    store=artifacts,
                    prepared=prepared,
                    query=query,
                    history=history,
                    service=service,
                ),
                root / "native-policy",
                custodian=custodian,
                prior_config=config,
            )
            qualified = chronology_qualification.QualificationConsumer.from_deployment(
                appointed.deployment, runtime_artifact_store=artifacts
            ).qualify(request=appointed.query, adapter=appointed.adapter)
            assert isinstance(qualified, chronology.NativeChronologyQualified)
            assert qualified.proof_result.verified_member_count == 1
            refused = appointed.service.resolve_and_persist_epoch(query=query)
            assert refused.failure_codes == (
                "epoch_fabric_source_production_authority_not_established",
            )

        signer = None
        source_deployment = appointed.deployment
        if decision_validity:
            signer = ManagedSourceTestSigner.create(artifacts, root / "private-signing")
            refused_profile = (appointed.deployment, signer.profile_ref)
            unsigned = build_service(
                registration,
                open_adapter(binding_ref, managed=True, decision_validity_profile=refused_profile),
                deployment=appointed.deployment,
            )
            with _actor(user):
                rejected = unsigned.resolve_and_persist_epoch(query=query)
            assert rejected.failure_codes == ("epoch_fabric_source_signing_profile_not_admitted",)
            assert (
                history.resolve_scope_history(scope=identity, authority_purpose=purpose).entries
                == ()
            )
            config = signer.enroll(
                appointed.config, requested_query_context_ref=query.requested_query_context_ref
            )
            source_deployment = build_semantic_epoch_native_deployment(config)

        source_profile = (source_deployment, signer.profile_ref) if signer is not None else None
        managed = build_service(
            registration,
            open_adapter(binding_ref, managed=True, decision_validity_profile=source_profile),
            deployment=source_deployment,
        )
        live_staging: list[str] = []
        native_staging = ManagedFabricSourceCutEpochBoundaryAdapter._persist_batch

        def check_live_staging(
            adapter: ManagedFabricSourceCutEpochBoundaryAdapter,
            selected_registration: epoch.EpochBoundarySourceRegistration,
            selected_query: epoch.EpochResolutionQuery,
            resolved: _ReconciledSourceCut,
        ) -> epoch.EpochBoundaryOwnerBatch:
            assert get_current_access_scope_or_none() == user
            with (
                closing(sqlite3.connect(rights_path, timeout=0.0)) as other_writer,
                pytest.raises(sqlite3.OperationalError, match="database is locked"),
            ):
                other_writer.execute("BEGIN IMMEDIATE")
            live_staging.append(resolved.basis.grant_event_sha256)
            return native_staging(adapter, selected_registration, selected_query, resolved)

        monkeypatch.setattr(
            ManagedFabricSourceCutEpochBoundaryAdapter, "_persist_batch", check_live_staging
        )
        assert (
            history.resolve_scope_history(scope=identity, authority_purpose=purpose).entries == ()
        )
        if mode == "prepare-expiry":
            native_prepare = managed._prepare_candidate

            def finish_after_expiry(
                selected_query: epoch.EpochResolutionQuery,
                refs: Mapping[str, tuple[ArtifactRef, ...]],
            ) -> epoch.PreparedSemanticEpoch:
                staged_candidate = native_prepare(selected_query, refs)
                assert staged_candidate.prepared_epoch_ref == prepared.prepared_epoch_ref
                remaining = (grant.expires_at - datetime.now(UTC)).total_seconds()
                assert remaining > 0
                time.sleep(remaining + 0.05)
                return staged_candidate

            with monkeypatch.context() as patch, _actor(user):
                patch.setattr(managed, "_prepare_candidate", finish_after_expiry)
                with pytest.raises(
                    FabricSourceCandidateRefusalError,
                    match="source_grant_expired_during_preparation",
                ):
                    managed.prepare_epoch_candidate(query=query, boundary_candidate_refs={})
            assert live_staging == [event]
            assert rights.current_head(request.grant_id).status == "expired"
            assert not history._heads_path.exists()
            return
        if mode == "expiry":
            with monkeypatch.context() as patch, _actor(user):
                staged_clock = _delay_head_selection(patch, expires_at=grant.expires_at)
                expired = managed.resolve_and_persist_epoch(query=query)
            assert len(staged_clock) == 1
            assert live_staging == [event]
            assert expired.status == "not_established" and expired.epoch_ref is None
            assert expired.failure_codes == ("epoch_fabric_source_grant_expired_at_effect",)
            assert rights.current_head(request.grant_id).status == "expired"
            assert (
                history.resolve_scope_history(scope=identity, authority_purpose=purpose).entries
                == ()
            )
            assert not history._heads_path.exists()
            [retained_attempt] = history._rows_path.read_bytes().splitlines()
            assert json.loads(retained_attempt)["epoch_ref"] == prepared.stamp.epoch_ref
            assert any(
                json.loads(line)["denied_reason"] == "source_grant_expired_at_effect"
                for line in rights_path.with_suffix(".access.jsonl").read_bytes().splitlines()
            )
            return

        with _actor(user):
            initial = managed.resolve_and_persist_epoch(query=query)
            assert initial.status == "appended", initial.failure_codes
            assert initial.epoch_ref == prepared.stamp.epoch_ref
            replay = managed.resolve_and_persist_epoch(query=query)
            assert replay.status == "no_change", replay.failure_codes
            assert replay.epoch_ref == initial.epoch_ref
        cold_artifacts = FileSystemCAS(artifacts.root)
        if signer is not None:
            cold_artifacts = cold_artifacts.for_tenant(_TENANT, _CELL)
        cold_history = FileSemanticEpochHistoryRepository(
            root=root / "history", artifacts=cold_artifacts
        )
        first_view = cold_history.resolve_scope_history(scope=identity, authority_purpose=purpose)
        assert first_view.head_refs == (initial.epoch_ref,)
        assert len(first_view.entries) == 1
        assert first_view.entries[0].manifest_ref == initial.semantic_manifest_ref
        assert live_staging == [event, event]

        issued = None
        if signer is not None:
            with _actor(user), rights.admit(user, request, ("derive",)):
                issued = issue_and_check_source_epoch(
                    artifacts,
                    root,
                    history,
                    epoch_manifest_ref=first_view.entries[0].manifest_ref,
                    source_bytes=admitted_bytes,
                    source_sha256=first_row["representation_bytes_sha256"],
                )

        original_prepared_bytes = artifacts.get_bytes(prepared.prepared_epoch_ref)
        with (
            _actor(capturer),
            owner.hold_current_generation(
                expected_history_sha256=selected_source_hash, connection=connection
            ) as frame,
            rights.admit(user, request, ("derive",)) as held_grant,
            cursors.hold_committed_partition_frontier(
                plan_id=plan.plan_id,
                partition_id="source",
                expected_ref=first_commit,
                expected_scope_sha256=capture_scope,
            ) as held_commit,
        ):
            capture = read_verified_partition_capture(frontier, held_commit.capture_ref)
            assert type(capture) is VerifiedPartitionCapture
            require_current_partition_capture(capture, reader=owner.reader, connection=connection)
            transport_path = owner.reader.transport_path
            transport_stat = transport_path.stat()
            assert capture.transport_identity.path == str(transport_path)
            assert capture.transport_identity.device == str(transport_stat.st_dev)
            assert capture.transport_identity.inode == str(transport_stat.st_ino)
            assert held_grant.grant_event_sha256 == event
            assert held_grant.grant.legal_profile == _LEGAL_PROFILE
            assert held_grant.grant.recipient.matches(user)
            assert held_grant.grant.window.start <= now.date() <= held_grant.grant.window.end
            assert frame.fixture_hash == capture.source_history_sha256 == selected_source_hash
            assert frame.current.rows[-1]["representation_bytes_sha256"] == observation.raw_sha256
            assert artifacts.get_bytes(prepared.prepared_epoch_ref) == original_prepared_bytes
            assert datetime.now(UTC) < held_grant.grant.expires_at

        with _actor(other_user):
            with (
                pytest.raises(SourceAccessRefusal, match="source_grant_recipient_mismatch"),
                rights.admit(other_user, request, ("derive",)),
            ):
                pytest.fail("the other real recipient used the selected user's grant")
            with pytest.raises(
                ValueError, match="fabric_source_cut_authenticated_recipient_mismatch"
            ):
                open_adapter(binding_ref).resolve_prepared_source_cut(
                    registration=registration,
                    query=query,
                    prepared_epoch_ref=prepared.prepared_epoch_ref,
                )

        later_document = _capture(
            documents, root / "facts", raw=b"<p>9 days</p>", visible=datetime.now(UTC)
        )
        later = read_document_source_observation(documents, later_document, source_id=source_id)
        actual = owner.reader.transport_path
        ready = actual.read_bytes()
        tampered = ready.replace(observation.raw_sha256.encode(), later.raw_sha256.encode())
        assert ready != tampered
        # Disturb the isolated transport only, leaving its old derived marker intact.
        actual.write_bytes(tampered)
        try:
            assert owner.reader.freeze(tenant_id=_TENANT).fixture_hash == selected_source_hash
            assert rights.current_head(request.grant_id).status == "current"
            with (
                _actor(capturer),
                pytest.raises(
                    FiniteSourceOwnerError,
                    match="managed source transport could not be verified",
                ) as failure,
                owner.hold_current_generation(
                    expected_history_sha256=selected_source_hash, connection=connection
                ),
            ):
                pytest.fail("the old index marker hid an actual different document")
            assert isinstance(failure.value.__cause__, ValueError)
            assert str(failure.value.__cause__) == (
                "actual JSONL source row differs from owner content"
            )
            with _actor(user):
                late_failure = managed.resolve_and_persist_epoch(query=query)
            assert late_failure.failure_codes == ("epoch_fabric_source_generation_not_current",)
            assert late_failure.epoch_ref is None
        finally:
            actual.write_bytes(ready)

        revoke = SourceUseRevocation(
            grant_id=request.grant_id,
            grant_event_sha256=event,
            holder=holder,
            rights_revision=2,
            reason="fixture-holder-withdrew-candidate-use",
            issued_at=datetime.now(UTC),
        )
        rights.revoke(
            SignedSourceUseRevocation(
                revocation=revoke, signature=holder_key.sign(revoke.signature_payload()).hex()
            )
        )
        with (
            _actor(capturer),
            owner.hold_current_generation(
                expected_history_sha256=selected_source_hash, connection=connection
            ),
            pytest.raises(SourceAccessRefusal, match="source_grant_revoked"),
            rights.admit(user, request, ("derive",)),
        ):
            pytest.fail("revocation permitted the same cut despite its exact source marker")
        with _actor(user):
            revoked = managed.resolve_and_persist_epoch(query=query)
        assert revoked.status == "not_established" and revoked.epoch_ref is None
        assert revoked.failure_codes == ("epoch_fabric_source_grant_revoked",)
        assert live_staging == [event, event]
        assert (
            cold_history.resolve_scope_history(scope=identity, authority_purpose=purpose).head_refs
            == first_view.head_refs
        )

        successor_request = request.model_copy(
            update={
                "grant_id": "managed-source-successor",
                "source_sha256": document_representation_sha256(later_document),
                "window": SourceDateWindow(
                    start=later.retrieved_at.date(), end=later.retrieved_at.date()
                ),
            }
        )
        renewed_at = datetime.now(UTC)
        successor_grant = SourceUseGrant(
            **successor_request.model_dump(mode="python"),
            holder=holder,
            recipient=recipient,
            effects=grant.effects,
            rights_revision=1,
            legal_profile=_LEGAL_PROFILE,
            storage_profile=grant.storage_profile,
            issued_at=renewed_at,
            effective_at=renewed_at,
            expires_at=renewed_at + timedelta(minutes=10),
        )
        successor_event = rights.issue(
            SignedSourceUseGrant(
                grant=successor_grant,
                signature=holder_key.sign(successor_grant.signature_payload()).hex(),
            )
        )
        with _actor(publisher):
            successor_source_hash = owner.publish_event(
                expected_history_sha256=selected_source_hash,
                version=DataVersion(
                    strategy=VersionStrategy.REVISION, value="2", timestamp=renewed_at
                ),
                row={
                    **first_row,
                    "source_version": "2",
                    "representation_bytes_sha256": later.raw_sha256,
                },
            )
        with (
            _actor(capturer),
            owner.hold_current_generation(
                expected_history_sha256=successor_source_hash, connection=connection
            ),
        ):
            second_commit = advance_bounded_source_partition(
                plan=plan,
                source_reader=owner.reader,
                connection_config=connection,
                cas_root=frontier_root,
                expected_prior_ref=first_commit,
            )
            second_receipt = cursors.load_partition_commit(second_commit)
            assert second_receipt.attempt.expected_prior_ref == first_commit
            assert second_receipt.attempt.capture_scope_sha256 == capture_scope
            assert cursors.load_partition_commit(first_commit) == first_receipt

        next_binding, next_registration = register(
            first_member,
            FabricSourceCutMemberBinding(
                frontier_commit_ref=second_commit,
                document_ref=later_document,
                request=successor_request,
                grant_event_sha256=successor_event,
            ),
        )
        successor_committed_at = second_receipt.committed_at
        assert successor_committed_at is not None
        next_query = _query(
            artifacts,
            identity,
            retrieved=later.retrieved_at,
            committed=successor_committed_at,
            purpose=purpose,
        )
        if signer is not None:
            # The prior independently signed query never admits the later source cut.
            stale_profile_service = build_service(
                next_registration,
                open_adapter(next_binding, managed=True, decision_validity_profile=source_profile),
                deployment=source_deployment,
            )
            with _actor(user):
                rejected = stale_profile_service.resolve_and_persist_epoch(query=next_query)
            assert rejected.failure_codes == ("epoch_fabric_source_signing_profile_not_admitted",)
            assert (
                cold_history.resolve_scope_history(
                    scope=identity, authority_purpose=purpose
                ).head_refs
                == first_view.head_refs
            )
            config = signer.enroll(
                config, requested_query_context_ref=next_query.requested_query_context_ref
            )
            revoked_config = config.model_copy(
                update={"revoked_key_ids": (signer.transition_owner.signer.key_id,)}
            )
            revoked_deployment = build_semantic_epoch_native_deployment(revoked_config)
            revoked = build_service(
                next_registration,
                open_adapter(
                    next_binding,
                    managed=True,
                    decision_validity_profile=(
                        revoked_deployment,
                        signer.profile_ref,
                    ),
                ),
                deployment=revoked_deployment,
            )
            with _actor(user):
                rejected = revoked.resolve_and_persist_epoch(query=next_query)
            assert rejected.failure_codes == ("epoch_fabric_source_signing_profile_not_admitted",)
            assert (
                cold_history.resolve_scope_history(
                    scope=identity, authority_purpose=purpose
                ).head_refs
                == first_view.head_refs
            )
            source_deployment = build_semantic_epoch_native_deployment(config)
            source_profile = (source_deployment, signer.profile_ref)
        next_service = build_service(
            next_registration,
            open_adapter(next_binding, managed=True, decision_validity_profile=source_profile),
            deployment=source_deployment,
        )
        with _actor(user):
            prepared_successor = next_service.prepare_epoch_candidate(
                query=next_query, boundary_candidate_refs={}
            )
            configured_successor = sign_native_epoch_scenario(
                SimpleNamespace(
                    store=artifacts,
                    prepared=prepared_successor,
                    query=next_query,
                    history=history,
                    service=next_service,
                ),
                root / "successor-native-policy",
                custodian=custodian,
                prior_config=config if signer is not None else appointed.config,
            )
            next_profile = (
                (configured_successor.deployment, signer.profile_ref)
                if signer is not None
                else None
            )
            admitted_successor = build_service(
                next_registration,
                open_adapter(next_binding, managed=True, decision_validity_profile=next_profile),
                deployment=configured_successor.deployment,
            )
            successor = admitted_successor.resolve_and_persist_epoch(query=next_query)
            assert successor.status == "appended", successor.failure_codes
            assert successor.epoch_ref == prepared_successor.stamp.epoch_ref
            assert successor.epoch_ref != initial.epoch_ref
            if issued is not None:
                assert signer is not None
                transition_ref = issued.verify_signed_change(
                    signer=signer,
                    config=configured_successor.config,
                    next_query_context_ref=next_query.requested_query_context_ref,
                )
                if mode == "decision-validity-http":
                    from tests._helpers.managed_source_epoch_http import (
                        assert_managed_source_epoch_http_readback,
                    )

                    with monkeypatch.context() as patch:
                        readback = assert_managed_source_epoch_http_readback(
                            root=root,
                            store=issued.store,
                            packet_ref=issued.packet_ref,
                            transition_ref=transition_ref,
                            native_query_context_ref=next_query.requested_query_context_ref,
                            deployment_config=configured_successor.config,
                            historical_cutoff=issued.historical_cutoff,
                            monkeypatch=patch,
                        )
                    assert readback.current_projection["scoped_epoch_refs"] == [
                        initial.epoch_ref,
                        successor.epoch_ref,
                    ]
                    assert readback.current_projection[
                        "decision_packet_ref"
                    ] == issued.packet_ref.model_dump(mode="json")
            else:
                retry = admitted_successor.resolve_and_persist_epoch(query=next_query)
                assert retry.status == "no_change", retry.failure_codes
                assert retry.epoch_ref == successor.epoch_ref

        final_view = cold_history.resolve_scope_history(scope=identity, authority_purpose=purpose)
        assert final_view.head_refs == (successor.epoch_ref,)
        assert final_view.entries[:1] == first_view.entries
        assert len(final_view.entries) == 2
        assert final_view.entries[-1].predecessor_refs == (initial.epoch_ref,)
        assert final_view.entries[-1].manifest_ref == successor.semantic_manifest_ref
        expected_staging = [event, event, successor_event, successor_event]
        if signer is None:
            expected_staging.append(successor_event)
        assert live_staging == expected_staging

        cold_source = replace(owner)
        cold_frontier = FileSystemCAS(scoped_frontier)
        with (
            _actor(capturer),
            cold_source.hold_current_generation(
                expected_history_sha256=successor_source_hash, connection=connection
            ) as cold_frame,
            rights.admit(user, successor_request, ("derive",)) as cold_grant,
            CursorStore(
                cold_frontier, index_root=frontier_scope.cursor_index_root
            ).hold_committed_partition_frontier(
                plan_id=plan.plan_id,
                partition_id="source",
                expected_ref=second_commit,
                expected_scope_sha256=capture_scope,
            ) as cold_commit,
        ):
            latest_capture = read_verified_partition_capture(cold_frontier, cold_commit.capture_ref)
            require_current_partition_capture(
                latest_capture, reader=cold_source.reader, connection=connection
            )
            assert cold_frame.current.rows[-1]["representation_bytes_sha256"] == later.raw_sha256
            assert cold_grant.grant_event_sha256 == successor_event

        effects = {
            tuple(row["metadata"]["effects"])
            for line in rights_path.with_suffix(".access.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if (row := json.loads(line))["decision"] == "admitted"
        }
        assert {("read",), ("store",), ("derive",), ("read", "derive", "store")} == effects
        assert artifacts.get_bytes(prepared.prepared_epoch_ref) == original_prepared_bytes
