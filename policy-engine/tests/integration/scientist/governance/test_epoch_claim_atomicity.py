"""The real epoch producer and Claim export share a publication boundary."""

from __future__ import annotations

import threading
import time
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactWriteOptions, FileSystemCAS
from polisyos.core.contracts.decision_validity import (
    DecisionBasisSection,
    DecisionDependencyKind,
    DecisionDependencyRef,
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
    EpochValidityBatchTarget,
)
from polisyos.scientist.evidence.claims.export import ClaimExportAudience, ClaimLedgerExport
from polisyos.scientist.evidence.claims.head_index import (
    ArtifactStoreDecisionPacketRootRepository,
    ClaimLedgerCurrentHeadProjection,
    ClaimLedgerHeadResolutionNonReceipt,
    FilesystemArtifactStoreClaimRootWalk,
    PacketBoundClaimLedgerSnapshot,
    _RepositoryClaimLedgerOwner,
)
from polisyos.scientist.evidence.claims.models import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
)
from polisyos.scientist.evidence.decision_readiness import DecisionReadiness
from polisyos.scientist.validation import DecisionValidityService
from tests.unit.scientist.evidence.claims.test_head_index import (
    _fixture_policy,
    _FixtureIssuanceVerifier,
    _FixturePolicyResolver,
    _FixtureRootIssuer,
    _initialize_owner_from_ledger,
)
from tests.unit.scientist.validation.test_decision_validity_service import (
    _runtime_reconciliation_fixture,
)
from tests.unit.scientist.validation.test_epoch_index_scan import _profile as _epoch_index_profile


def _claim_and_epoch_owners(tmp_path: Path):
    fixture = _runtime_reconciliation_fixture(tmp_path)
    epoch_index_scratch = tmp_path / "epoch-index-scratch"
    epoch_index_scratch.mkdir()
    service = DecisionValidityService(
        fixture.store,
        epoch_index_resource_profile=_epoch_index_profile(tmp_path),
        epoch_index_scratch_directory=epoch_index_scratch,
        epoch_transition_verifier=fixture.verifier,
        epoch_denominator_reconciliation_reader=fixture.reader,
    )
    evidence = fixture.store.put_bytes(
        b"independent claim evidence",
        ArtifactWriteOptions(kind="fixture.independent", media_type="text/plain"),
    )
    claim = ClaimRecord(
        claim_id="independent",
        run_id="epoch-fence",
        claim_type=ClaimType.FACTUAL,
        text="This separate claim remains available.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.PUBLISHABLE,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        evidence_refs=[evidence],
    )
    policy = _fixture_policy(fixture.store)
    owner = _RepositoryClaimLedgerOwner(
        store=fixture.store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(fixture.store),
        issuance_verifier=_FixtureIssuanceVerifier(fixture.store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=fixture.store, verifier_provenance_ref=policy.verifier_provenance_ref
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=fixture.store, artifact_root=fixture.store.root
        ),
        completed_batches=service,
    )
    prepared, packet_ref, _ = _initialize_owner_from_ledger(
        owner=owner,
        store=fixture.store,
        ledger=ClaimLedger(run_id="epoch-fence", claims=[claim]),
    )
    dependency_key = "epoch::focused-owner"
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="epoch_claim_lineage",
        policy_fingerprint="epoch_claim_policy",
        knowledge_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                    key=dependency_key,
                    artifact_id=str(fixture.runtime_targets[0].artifact_id),
                )
            ]
        ),
    )
    service.register_decision_packet(
        packet_ref=str(packet_ref.artifact_id),
        envelope=envelope,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
            dependency_keys=envelope.dependency_keys(),
        ),
    )
    impact = service.persist_epoch_impact_snapshot(
        dependency_keys=(dependency_key,), requested_query_context_ref=fixture.query_ref
    )
    assert fixture.verifier.receipt is not None
    fixture.verifier.receipt = fixture.verifier.receipt.model_copy(
        update={
            "dependency_denominator_ref": impact.snapshot.decision_impact_denominator_ref,
            "targets": tuple(
                EpochValidityBatchTarget(
                    packet_ref=target.packet_ref,
                    decision_lineage_key=target.decision_lineage_key,
                    dependency_key=target.dependency_key,
                    status=DecisionValidityStatus.STALE,
                    reason="epoch_advanced",
                )
                for target in impact.snapshot.targets
            ),
        }
    )
    fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=impact.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    separate_claim = claim.model_copy(update={"claim_id": "unrelated", "run_id": "other-fence"})
    separate, _, _ = _initialize_owner_from_ledger(
        owner=owner,
        store=fixture.store,
        ledger=ClaimLedger(run_id="other-fence", claims=[separate_claim]),
    )
    return fixture, service, owner, prepared.owner_key, separate.owner_key, packet_ref


def test_late_completed_batch_between_scan_and_publication_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture, service, owner, owner_key, separate_key, _ = _claim_and_epoch_owners(tmp_path)
    import polisyos.scientist.evidence.claims.head_index as head_index_module

    finished = threading.Event()
    failures: list[BaseException] = []

    def complete_batch() -> None:
        try:
            service.admit_epoch_validity_batch(
                transition_artifact_ref=fixture.transition_ref,
                requested_query_context_ref=fixture.query_ref,
            )
        except BaseException as error:
            failures.append(error)
        finally:
            finished.set()

    writer = threading.Thread(target=complete_batch)
    original_scan = head_index_module._resolve_claim_pending_projection

    def complete_during_inventory(*args, **kwargs):
        # The producer's lock is not held for the potentially long CAS walk.
        writer.start()
        assert finished.wait(15)
        return original_scan(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(
            head_index_module, "_resolve_claim_pending_projection", complete_during_inventory
        )
        raced = owner.export_current(owner_key=owner_key, audience=ClaimExportAudience.PUBLIC)
    writer.join(timeout=20)
    assert not writer.is_alive() and not failures
    assert isinstance(raced, ClaimLedgerHeadResolutionNonReceipt)
    assert raced.code == "claim_epoch_snapshot_unavailable"
    assert len(service.enumerate_completed_epoch_batch_evidence()) == 1
    # This packet was affected. Fresh discovery freezes it until the bridge
    # consumes the completed batch, while a separate packet stays available.
    retried = owner.export_current(owner_key=owner_key, audience=ClaimExportAudience.PUBLIC)
    assert isinstance(retried, ClaimLedgerExport)
    assert retried.metadata["claim_currentness"] == "not_established"
    assert retried.claims[0].visible is False
    separate = owner.export_current(owner_key=separate_key, audience=ClaimExportAudience.PUBLIC)
    assert isinstance(separate, ClaimLedgerExport)
    assert separate.metadata["claim_currentness"] == "current"
    assert separate.claims[0].visible is True


def test_epoch_owner_commit_waits_only_for_final_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture, service, owner, owner_key, _, _ = _claim_and_epoch_owners(tmp_path)
    import polisyos.scientist.evidence.claims.export as export_module

    started, finished = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def complete_batch() -> None:
        started.set()
        try:
            service.admit_epoch_validity_batch(
                transition_artifact_ref=fixture.transition_ref,
                requested_query_context_ref=fixture.query_ref,
            )
        except BaseException as error:
            failures.append(error)
        finally:
            finished.set()

    writer = threading.Thread(target=complete_batch)
    original = export_module._format_resolved_claim_ledger

    def format_while_writer_waits(*args, **kwargs):
        writer.start()
        assert started.wait(2)
        assert not finished.wait(0.1)
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(export_module, "_format_resolved_claim_ledger", format_while_writer_waits)
        before = owner.export_current(owner_key=owner_key, audience=ClaimExportAudience.PUBLIC)
    writer.join(timeout=20)
    assert not writer.is_alive() and not failures and finished.is_set()
    assert isinstance(before, ClaimLedgerExport)
    assert before.metadata["claim_currentness"] == "current"
    assert len(service.enumerate_completed_epoch_batch_evidence()) == 1

    class UnfencedProvider:
        def enumerate_completed_epoch_batch_evidence(self):
            return ()

        def hold_completed_epoch_snapshot(self):
            return nullcontext(())

    unfenced = replace(owner, completed_batches=UnfencedProvider()).export_current(
        owner_key=owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert isinstance(unfenced, ClaimLedgerHeadResolutionNonReceipt)
    assert unfenced.code == "claim_epoch_snapshot_unavailable"
    foreign_owner = DecisionValidityService(FileSystemCAS(tmp_path / "other-cas"))
    foreign = replace(owner, completed_batches=foreign_owner).export_current(
        owner_key=owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert isinstance(foreign, ClaimLedgerHeadResolutionNonReceipt)
    assert foreign.code == "claim_epoch_snapshot_unavailable"


def test_busy_epoch_owner_refuses_without_waiting_under_claim_lock(tmp_path: Path) -> None:
    _, service, owner, owner_key, _, _ = _claim_and_epoch_owners(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def hold_epoch_writer() -> None:
        with service._state.owner_transaction():
            entered.set()
            release.wait(20)

    writer = threading.Thread(target=hold_epoch_writer)
    writer.start()
    assert entered.wait(5)
    started = time.monotonic()
    try:
        refused = owner.export_current(owner_key=owner_key, audience=ClaimExportAudience.PUBLIC)
    finally:
        release.set()
        writer.join(timeout=5)
    assert not writer.is_alive()
    assert time.monotonic() - started < 10
    assert isinstance(refused, ClaimLedgerHeadResolutionNonReceipt)
    assert refused.code == "claim_epoch_snapshot_unavailable"


def test_epoch_crash_pending_freezes_only_affected_packet_and_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture, service, owner, owner_key, separate_key, packet_ref = _claim_and_epoch_owners(tmp_path)

    def crash_after_durable_pending(*args, **kwargs):
        raise RuntimeError("injected_epoch_crash")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_apply_event_to_packet", crash_after_durable_pending)
        with pytest.raises(RuntimeError, match="injected_epoch_crash"):
            service.admit_epoch_validity_batch(
                transition_artifact_ref=fixture.transition_ref,
                requested_query_context_ref=fixture.query_ref,
            )
    pending = service._state.list_epoch_pending()
    assert len(pending) == 1
    assert service.enumerate_completed_epoch_batch_evidence() == ()

    restarted = DecisionValidityService(
        fixture.store,
        epoch_transition_verifier=fixture.verifier,
        epoch_denominator_reconciliation_reader=fixture.reader,
    )
    owner = replace(owner, completed_batches=restarted)
    frozen = owner.export_current(owner_key=owner_key, audience=ClaimExportAudience.PUBLIC)
    assert isinstance(frozen, ClaimLedgerExport)
    assert frozen.metadata["epoch_pending_batch_ids"] == [pending[0].batch_id]
    assert frozen.metadata["claim_bridge_pending"] is True
    assert frozen.metadata["claim_currentness"] == "not_established"
    assert frozen.claims[0].visible is False
    snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot)
    assert snapshot.current_head_projection.schema_version.endswith(".v2")
    assert snapshot.current_head_projection.epoch_pending_batch_ids == (pending[0].batch_id,)
    assert snapshot.current_head_projection.claim_bridge_pending is True
    raw_projection = snapshot.current_head_projection.model_dump(mode="python")
    with pytest.raises(ValidationError, match="claim_owner_pending_projection_invalid"):
        ClaimLedgerCurrentHeadProjection.model_validate(
            {**raw_projection, "claim_bridge_pending": False}
        )
    with pytest.raises(ValidationError, match="claim_owner_pending_projection_invalid"):
        ClaimLedgerCurrentHeadProjection.model_validate(
            {
                **raw_projection,
                "schema_version": "polisyos.claim-ledger.current-head-projection.v1",
                "epoch_pending_batch_ids": (),
            }
        )
    separate = owner.export_current(owner_key=separate_key, audience=ClaimExportAudience.PUBLIC)
    assert isinstance(separate, ClaimLedgerExport)
    assert separate.metadata["claim_currentness"] == "current"
    assert separate.claims[0].visible is True

    resumed = restarted.admit_epoch_validity_batch(
        transition_artifact_ref=fixture.transition_ref,
        requested_query_context_ref=fixture.query_ref,
    )
    assert resumed.state == "completed"
    assert restarted._state.list_epoch_pending() == ()
    still_frozen = owner.export_current(owner_key=owner_key, audience=ClaimExportAudience.PUBLIC)
    assert isinstance(still_frozen, ClaimLedgerExport)
    assert still_frozen.metadata.get("epoch_pending_batch_ids", []) == []
    assert still_frozen.metadata["claim_currentness"] == "not_established"
    assert still_frozen.claims[0].visible is False


def test_async_delivery_holds_owner_fence_across_await_and_rejects_wrong_packet(
    tmp_path: Path,
) -> None:
    import anyio

    from tests.unit.fabric.ingestion.test_source_rights import _grant, _issue, _journal, _material

    fixture, service, owner, owner_key, _, packet_ref = _claim_and_epoch_owners(tmp_path)
    holder, recipient, scope, key, _, _ = _material()
    rights = _journal(tmp_path / "rights.sqlite3", holder, key)
    grant = _grant(grant_id="reentry", holder=holder, recipient=recipient, effects=("read",))
    _issue(rights, grant, key)
    started, finished = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def complete_batch() -> None:
        started.set()
        try:
            service.admit_epoch_validity_batch(
                transition_artifact_ref=fixture.transition_ref,
                requested_query_context_ref=fixture.query_ref,
            )
        except BaseException as error:
            failures.append(error)
        finally:
            finished.set()

    writer = threading.Thread(target=complete_batch)

    async def exercise() -> None:
        async def send(_head, export, check_live):
            writer.start()
            assert started.wait(2)
            await anyio.sleep(0.1)
            assert not finished.is_set()
            assert export.metadata["claim_currentness"] == "current"
            assert await check_live.checkpoint() > 0
            with pytest.raises(RuntimeError, match="owner_delivery_reentry_forbidden"):
                owner.resolve_current(owner_key=owner_key)
            with pytest.raises(RuntimeError, match="owner_delivery_reentry_forbidden"):
                service.admit_epoch_validity_batch(
                    transition_artifact_ref=fixture.transition_ref,
                    requested_query_context_ref=fixture.query_ref,
                )
            with (
                pytest.raises(RuntimeError, match="owner_delivery_reentry_forbidden"),
                rights.admit(scope, grant, ("read",)),
            ):
                pytest.fail("a delivery callback cannot re-enter source rights")
            with (
                pytest.raises(RuntimeError, match="owner_delivery_reentry_forbidden"),
                rights.installing_sources({}),
            ):
                pytest.fail("a delivery callback cannot re-enter source enrollment")
            return "sent"

        result = await owner.apply_current_export_async(
            owner_key=owner_key,
            audience=ClaimExportAudience.PUBLIC,
            expected_packet_ref=packet_ref,
            timeout_seconds=120,
            apply=send,
        )
        assert result == "sent"

    anyio.run(exercise)
    writer.join(timeout=20)
    assert not writer.is_alive() and not failures and finished.is_set()
    called: list[bool] = []
    wrong = owner.apply_current_export(
        owner_key=owner_key,
        audience=ClaimExportAudience.PUBLIC,
        expected_packet_ref=fixture.runtime_targets[0],
        apply=lambda _head, _export: called.append(True),
    )
    assert isinstance(wrong, ClaimLedgerHeadResolutionNonReceipt)
    assert called == []


def test_async_delivery_timeout_does_not_send_later(tmp_path: Path) -> None:
    import anyio

    _, _, owner, owner_key, _, packet_ref = _claim_and_epoch_owners(tmp_path)
    sent: list[bool] = []

    async def exercise() -> None:
        async def delayed_send(_head, _export, check_live):
            await anyio.sleep(0.2)
            await check_live.checkpoint()
            sent.append(True)

        with pytest.raises(TimeoutError):
            await owner.apply_current_export_async(
                owner_key=owner_key,
                audience=ClaimExportAudience.PUBLIC,
                expected_packet_ref=packet_ref,
                timeout_seconds=0.05,
                apply=delayed_send,
            )
        await anyio.sleep(0.25)
        assert sent == []

    anyio.run(exercise)


def test_cancelled_async_delivery_finishes_before_return_and_never_sends_late(
    tmp_path: Path,
) -> None:
    import anyio

    _, _, owner, owner_key, _, packet_ref = _claim_and_epoch_owners(tmp_path)
    sent: list[bool] = []

    async def exercise() -> None:
        started, stopped = anyio.Event(), anyio.Event()

        async def delayed_send(_head, _export, check_live):
            started.set()
            try:
                try:
                    await anyio.sleep(1)
                except anyio.get_cancelled_exc_class():
                    pass
                await check_live.checkpoint()
                sent.append(True)
            finally:
                stopped.set()

        async def deliver() -> None:
            await owner.apply_current_export_async(
                owner_key=owner_key,
                audience=ClaimExportAudience.PUBLIC,
                expected_packet_ref=packet_ref,
                timeout_seconds=120,
                apply=delayed_send,
            )

        async with anyio.create_task_group() as group:
            group.start_soon(deliver)
            with anyio.fail_after(120):
                await started.wait()
            group.cancel_scope.cancel()
        assert stopped.is_set()
        await anyio.sleep(0.05)
        assert sent == []

    anyio.run(exercise)


def test_async_delivery_refuses_a_busy_claim_lock_without_waiting(tmp_path: Path) -> None:
    import anyio

    _, _, owner, owner_key, _, _ = _claim_and_epoch_owners(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def hold_claim_lock() -> None:
        def locked(_head):
            entered.set()
            release.wait(20)

        owner._head_cas().export_locked(owner_key=owner_key, formatter=locked)

    holder = threading.Thread(target=hold_claim_lock)
    holder.start()
    assert entered.wait(10)

    async def exercise() -> None:
        async def forbidden(_head, _export, _lease):
            pytest.fail("a busy owner cannot start delivery")

        result = await owner.apply_current_export_async(
            owner_key=owner_key,
            audience=ClaimExportAudience.PUBLIC,
            timeout_seconds=5,
            apply=forbidden,
        )
        assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
        assert result.code == "claim_head_conflict"

    try:
        anyio.run(exercise)
    finally:
        release.set()
        holder.join(timeout=5)
    assert not holder.is_alive()
