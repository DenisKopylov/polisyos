"""Read a prepared finite source boundary independently of its producer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import ArtifactRef, ArtifactWriteOptions, FileSystemCAS
from polisyos.core.canon import to_canonical_bytes
from polisyos.core.contracts import epoch as epoch_contract
from polisyos.core.security import tenant_scope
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
from polisyos.fabric.docs.library import (
    DocumentTransport,
    begin_document_capture,
    document_representation_sha256,
    persist_http_document,
)
from polisyos.fabric.docs.types import DocSourceSpec
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
)
from polisyos.fabric.storage.tenant_cas import TenantSidecarScope, tenant_scoped_cas_root
from polisyos.ir.world.ids import doc_source_id
from polisyos.runtime.quality import chronology_qualification
from polisyos.runtime.quality import semantic_epoch as epoch
from polisyos.runtime.quality.epoch_source_boundary import (
    FabricSourceCutBinding,
    FabricSourceCutEpochBoundaryAdapter,
    FabricSourceCutMemberBinding,
    persist_fabric_source_cut_binding,
)
from polisyos.runtime.quality.semantic_epoch_store import FileSemanticEpochHistoryRepository
from tests._helpers.source_progress import finite_source_reader, write_source_history

_TENANT = "8c7caa03-a32c-4666-b742-9b262ae7cf48"
_CELL = "940cd416-8bb4-46e5-a3e4-81129c89d645"
_PURPOSE = "decision_validity_epoch_transition"
_URL = "https://source.example.test/owned-observation"


def _capture(
    documents: FileSystemCAS, facts: Path, *, raw: bytes, visible: datetime
) -> ArtifactRef:
    outcome = persist_http_document(
        cas=documents,
        fact_log_root=facts,
        source=DocSourceSpec(
            canonical_url=_URL,
            license="controlled test source",
            retrieved_at=visible,
            jurisdiction="US",
            language="en",
            source_type="controlled_fixture",
            publisher="Source Holder",
        ),
        mime="text/html",
        raw_bytes=raw,
        transport=DocumentTransport(
            requested_url=_URL,
            final_url=_URL,
            redirect_chain=(),
            status_code=200,
            content_type="text/html",
            retrieved_at=visible,
            byte_size=len(raw),
            max_bytes=1024,
        ),
        attempt=begin_document_capture(documents, _URL),
    )
    return outcome.representation_ref


def _query(
    artifacts: FileSystemCAS,
    identity: epoch.EpochScopeIdentity,
    *,
    retrieved: datetime,
    committed: datetime,
    purpose: str = _PURPOSE,
) -> epoch.EpochResolutionQuery:
    effect, knowledge, admission = (
        artifacts.put_bytes(
            encoded.encode(),
            ArtifactWriteOptions(kind=kind, media_type="application/vnd.polisyos.epoch+json"),
        )
        for kind, encoded in (
            ("epoch.coordinate.valid-date.v1", retrieved.date().isoformat()),
            ("epoch.coordinate.knowledge-time.v1", committed.isoformat()),
            ("epoch.coordinate.admission-time.v1", committed.isoformat()),
        )
    )
    return epoch.build_epoch_resolution_query_from_evidence(
        artifact_store=artifacts,
        scope_identity=identity,
        authority_purpose=purpose,
        valid_effect_coordinate_evidence_ref=effect,
        visibility_knowledge_cutoff_evidence_ref=knowledge,
        purpose_admission_cutoff_evidence_ref=admission,
    )


def test_prepared_source_cut_reopens_exact_candidate_and_refuses_unrecorded_successor(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    artifacts = FileSystemCAS(root / "epoch")
    documents = FileSystemCAS(root / "documents").for_tenant(_TENANT, _CELL)
    frontier_root = root / "frontier"
    scoped_frontier = tenant_scoped_cas_root(frontier_root, _TENANT)
    frontier = FileSystemCAS(scoped_frontier)
    frontier_scope = TenantSidecarScope.for_base_root(frontier_root, _TENANT, cell_id=_CELL)
    cursors = CursorStore(frontier, index_root=frontier_scope.cursor_index_root)
    holder = SourceHolder(issuer_id="source-holder", tenant_id="holder", cell_id="holder-cell")
    recipient = SourceRecipient(tenant_id=_TENANT, cell_id=_CELL, subject="source-reader")
    signer = Ed25519PrivateKey.generate()
    keys = {holder: signer.public_key().public_bytes_raw()}
    rights_path = root / "rights.sqlite"
    rights = SourceRightsJournal(rights_path, holder_keys=keys)
    now = datetime.now(UTC)

    with tenant_scope(None, tenant_id=_TENANT, cell_id=_CELL):
        original = _capture(documents, root / "facts", raw=b"<p>12 days</p>", visible=now)
        source_id = doc_source_id(canonical_url=_URL, official_id=None)
        observation = read_document_source_observation(documents, original, source_id=source_id)
        request = SourceUseRequest(
            grant_id="source-prior",
            source_id=source_id,
            source_sha256=document_representation_sha256(original),
            purpose=_PURPOSE,
            audience="local-rehearsal",
            window=SourceDateWindow(start=now.date(), end=now.date()),
        )
        grant = SourceUseGrant(
            **request.model_dump(mode="python"),
            holder=holder,
            recipient=recipient,
            effects=("read", "derive", "store"),
            rights_revision=1,
            legal_profile="local-policy",
            storage_profile="native-retention",
            issued_at=now,
            effective_at=now,
            expires_at=now + timedelta(days=1),
        )
        grant_event = rights.issue(
            SignedSourceUseGrant(
                grant=grant, signature=signer.sign(grant.signature_payload()).hex()
            )
        )
        row = {
            "event_id": source_id,
            "source_version": "1",
            "cursor": 1,
            "representation_bytes_sha256": observation.raw_sha256,
        }
        transport = root / "observations.jsonl"
        transport.write_bytes(to_canonical_bytes(row) + b"\n")
        reader = finite_source_reader(
            root / "source-history",
            connector_id="owned_documents",
            dataset_id="observations",
            schema_id="test.source_observations",
            snapshots=[("1", [row])],
            transport_path=transport,
        )
        plan = build_partitioned_ingestion_plan(
            plan_id="owned-source",
            connector_id="owned_documents",
            dataset_id="observations",
            partition_key="default",
            tenant_id=_TENANT,
            partitions=[{"partition_id": "source"}],
        )
        connection = ConnectionConfig(url=transport.as_uri())
        first = advance_bounded_source_partition(
            plan=plan,
            source_reader=reader,
            connection_config=connection,
            cas_root=frontier_root,
            expected_prior_ref=None,
        )
        first_receipt = cursors.load_partition_commit(first)
        assert first_receipt.committed_at is not None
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
                    "audience": request.audience,
                    "source_recipient": recipient.subject,
                    "physical_replay_scope_sha256": capture_scope,
                }
            ),
        )
        binding = FabricSourceCutBinding(
            scope_identity=identity,
            plan_id=plan.plan_id,
            partition_id="source",
            capture_scope_sha256=capture_scope,
            connector_id=plan.connector_id,
            dataset_id=plan.dataset_id,
            partition_key=plan.partition_key,
            recipient=recipient,
            document_source_id=source_id,
            purpose=_PURPOSE,
            audience=request.audience,
            members=(
                FabricSourceCutMemberBinding(
                    frontier_commit_ref=first,
                    document_ref=original,
                    request=request,
                    grant_event_sha256=grant_event,
                ),
            ),
        )
        binding_ref = persist_fabric_source_cut_binding(artifacts, binding=binding)
        registration = epoch.EpochBoundarySourceRegistration(
            registration_id="owned-source",
            owner_kind="fabric_source_cut",
            opaque_scope_binding_ref=identity.scope_identity_ref,
            owner_source_ref=str(binding_ref.artifact_id),
        )
        adapter = FabricSourceCutEpochBoundaryAdapter(
            artifacts=artifacts,
            documents=documents,
            rights_reader=SQLiteSourceRightsReader(rights_path, holder_public_keys=keys),
            frontier_artifacts=frontier,
            cursors=cursors,
            bindings={registration.owner_source_ref: binding_ref},
        )
        history = FileSemanticEpochHistoryRepository(root=root / "history", artifacts=artifacts)
        facet = artifacts.put_bytes(
            epoch_contract.canonical_epoch_bytes({"semantic_value": "owned-test-profile"}),
            ArtifactWriteOptions(
                kind="epoch.semantic_facet_source.v1",
                media_type="application/vnd.polisyos.epoch+json",
                canon=epoch_contract.epoch_canon_info(),
            ),
        )
        service = epoch.SemanticEpochService(
            boundary_registry=epoch.build_boundary_registry((registration,)),
            boundary_adapters={adapter.owner_kind: adapter},
            facet_registry=epoch.build_facet_registry(
                (
                    epoch.SemanticFacetRegistration(
                        facet_id="profile",
                        source_binding_ref=str(facet.artifact_id),
                    ),
                )
            ),
            facet_provider=epoch.ArtifactSemanticFacetProvider(
                artifacts=artifacts,
                source_refs={str(facet.artifact_id): facet},
            ),
            history=history,
            artifact_store=artifacts,
            qualification_consumer=chronology_qualification.QualificationConsumer.from_unallocated_policy_authority(),
            chronology_adapter=epoch.SemanticEpochQualificationAdapter.from_unallocated_policy_authority(
                history=history,
                artifacts=artifacts,
            ),
        )
        query = _query(artifacts, identity, retrieved=now, committed=first_receipt.committed_at)
        prepared = service.prepare_epoch_candidate(query=query, boundary_candidate_refs={})

        fresh_frontier = FileSystemCAS(scoped_frontier)
        verifier = FabricSourceCutEpochBoundaryAdapter(
            artifacts=FileSystemCAS(artifacts.root),
            documents=FileSystemCAS(documents.root).for_tenant(_TENANT, _CELL),
            rights_reader=SQLiteSourceRightsReader(rights_path, holder_public_keys=keys),
            frontier_artifacts=fresh_frontier,
            cursors=CursorStore(fresh_frontier, index_root=frontier_scope.cursor_index_root),
            bindings={registration.owner_source_ref: binding_ref},
        )
        batch = verifier.resolve_prepared_source_cut(
            registration=registration,
            query=query,
            prepared_epoch_ref=prepared.prepared_epoch_ref,
        )
        assert batch.registration_id == registration.registration_id
        assert batch.assessments[0].disposition == "applicable"
        without_profile = prepared.prepared_epoch_ref.model_copy(
            update={"manifest_profile_sha256": None}
        )
        with pytest.raises(ValueError, match="fabric_source_cut_prepared_profile_missing"):
            verifier.resolve_prepared_source_cut(
                registration=registration,
                query=query,
                prepared_epoch_ref=without_profile,
            )
        different_cut = _query(
            artifacts,
            identity,
            retrieved=now,
            committed=first_receipt.committed_at + timedelta(microseconds=1),
        )
        with pytest.raises(
            ValueError, match="fabric_source_cut_prepared_query_or_registration_mismatch"
        ):
            verifier.resolve_prepared_source_cut(
                registration=registration,
                query=different_cut,
                prepared_epoch_ref=prepared.prepared_epoch_ref,
            )
        assert service.resolve_and_persist_epoch(query=query).failure_codes == (
            "epoch_fabric_source_production_authority_not_established",
        )

        selected = prepared.prepared_epoch_ref
        marker = artifacts.get_bytes(selected)
        later = _capture(documents, root / "facts", raw=b"<p>9 days</p>", visible=datetime.now(UTC))
        late = read_document_source_observation(documents, later, source_id=source_id)
        second = {
            **row,
            "source_version": "2",
            "cursor": 2,
            "representation_bytes_sha256": late.raw_sha256,
        }
        transport.write_bytes(b"".join(to_canonical_bytes(item) + b"\n" for item in [row, second]))
        write_source_history(reader, [("1", [row]), ("2", [row, second])])
        advance_bounded_source_partition(
            plan=plan,
            source_reader=reader,
            connection_config=connection,
            cas_root=frontier_root,
            expected_prior_ref=first,
        )
        with pytest.raises(ValueError, match="fabric_source_cut_registered_denominator_mismatch"):
            verifier.resolve_prepared_source_cut(
                registration=registration,
                query=query,
                prepared_epoch_ref=selected,
            )
        assert artifacts.get_bytes(selected) == marker
        assert cursors.load_partition_commit(first) == first_receipt
