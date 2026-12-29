"""Exercise scoped signature custody through held public releases and the native ledger."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    Ed25519Signer,
    FileSystemCAS,
    KeyPair,
)
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.security import AccessScope, PIIAccessLevel, PolicyOSRole
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.container import RuntimeContainerOverrides
from polisyos.runtime.http.routes import public_decisions
from polisyos.runtime.http.services.control.observation_lifecycle import (
    ObservationBasis,
    ObservationIntent,
    ObservationLifecycleService,
    ObservationProfile,
    ObservationProvider,
    ObservationProviderCharge,
    ObservationRecheckCommand,
    ObservationRevisionCommand,
    SignedObservationCharge,
)
from polisyos.runtime.quality.institutional_event_intake import InstitutionalEventScope
from polisyos.runtime.quality.published_signature_currentness import (
    _INVENTORY,
    PublishedSignatureCurrentnessRequest,
    PublishedSignatureCurrentnessTrust,
    PublishedSignatureInventory,
    PublishedSignatureMember,
    SignatureCustodySource,
    _inventory_refs,
    _put,
    execute_published_signature_currentness,
    make_public_signature_observation_reader,
    persist_published_signature_inventory,
    read_published_signature_currentness,
    read_published_signature_obligation,
    record_published_signature_reaction,
)
from polisyos.scientist.governance.continuous import governed_public_record
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.institutional_event_intake import InstitutionalIntakeFixture
from tests.unit.runtime.http.test_public_export import (
    _TENANT,
    _build_publication_case,
    _issue_and_read,
    _prepare_and_authorize,
)
from tests.unit.runtime.http.test_runtime_api_authz import _AllowOPA

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from polisyos.scientist.governance.continuous import (
        GovernedPublicCustodyBinding,
        GovernedPublicRecordOwner,
        GovernedPublicSignatureObservation,
    )
    from tests.unit.runtime.http.test_public_export import _PublicationCase

_OLD = "old-test-custodian"
_NEW = "successor-test-custodian"
_PRICE = Decimal("0.75")
_LIMIT = Decimal("1.50")
_PUBLIC_GET = "/api/v1/public-decisions/verification"


def _selected(ref: ArtifactRef) -> SelectedArtifactRef:
    return SelectedArtifactRef.model_validate(ref.model_dump())


def _actor(cell: str, principal: str = _OLD) -> AccessScope:
    return AccessScope(
        tenant_id=_TENANT,
        cell_id=cell,
        principal_type="user",
        user_sub=principal,
        roles=frozenset({PolicyOSRole.ADMIN}),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=True,
    )


@dataclass
class _Clock:
    at: datetime

    def read(self) -> datetime:
        return self.at


@contextmanager
def _public_client(
    case: _PublicationCase,
    reader: Callable[[GovernedPublicCustodyBinding], GovernedPublicSignatureObservation | None],
) -> Iterator[tuple[TestClient, GovernedPublicRecordOwner]]:
    app = create_runtime_api_app(
        cas_root=case.context.cas_root,
        core_runs_root=case.context.cas_root / "runs",
        catalog_source_selection=case.catalog_source,
        enable_security_middlewares=True,
        identity_provider=case.provider,
        cell_registry=case.registry,
        opa_client=_AllowOPA(),
        container_overrides=RuntimeContainerOverrides(
            runtime_api_context=case.context,
            decision_validity_service=case.decision_validity,
            claim_ledger_owner=case.claim_owner,
            public_signature_currentness_reader=reader,
        ),
    )
    owner = app.state.runtime_container.public_decision_verification_service.governed_owner
    assert owner is not None
    owner._synthetic_public_read_root_custody_for_tests = True
    with TestClient(app) as client:
        yield client, owner


@dataclass
class _IndependentProvider:
    """A distinct signer and independently tracked physical provider transactions."""

    clock: _Clock
    position_batches: tuple[tuple[int, ...], ...]
    key: KeyPair = field(default_factory=KeyPair.generate)
    delivered: dict[str, SignedObservationCharge] = field(default_factory=dict)

    def provider(self) -> ObservationProvider:
        return ObservationProvider(
            "test-observation-processor",
            self.key.public_key.public_bytes_raw(),
            self.dispatch,
            lambda intent: self.delivered.get(intent.event_id),
        )

    def dispatch(self, intent: ObservationIntent) -> SignedObservationCharge:
        assert intent.event_id not in self.delivered
        transaction = len(self.delivered)
        charge = ObservationProviderCharge(
            event_id=intent.event_id,
            intent_sha256=intent.digest,
            checked_at=self.clock.read(),
            transaction_id=f"charge-{transaction}",
            charged_usd=_PRICE,
            observed_sequences=self.position_batches[transaction],
        )
        receipt = SignedObservationCharge(
            charge=charge,
            signature=self.key.private_key.sign(charge.signature_payload()).hex(),
        )
        self.delivered[intent.event_id] = receipt
        return receipt


@dataclass
class _Subject:
    member: PublishedSignatureMember
    source: SignatureCustodySource
    intake: InstitutionalIntakeFixture
    service: ObservationLifecycleService
    provider: _IndependentProvider

    def at(self, when: datetime) -> SignatureCustodySource:
        ref, trust = self.intake.publish(when, as_of=when)
        return self.source.model_copy(update={"intake_ref": _selected(ref), "event_trust": trust})


def _subject(
    store: FileSystemCAS,
    root: Path,
    case: _PublicationCase,
    owner: GovernedPublicRecordOwner,
    record_id: str,
    clock: _Clock,
    initial_cut: datetime,
    *,
    positions: tuple[tuple[int, ...], ...],
    reserve: Decimal,
) -> _Subject:
    from polisyos.core.artifacts import PutOptions

    local_tenant = ArtifactTenantContextInfo(tenant_id=_TENANT, cell_id=case.cell_id)

    def input_for(kind: str) -> SelectedArtifactRef:
        return _selected(
            store.put_json(
                {"subject": record_id, "input": kind},
                PutOptions(kind=kind, media_type="application/json", tenant_context=local_tenant),
                return_selected_profile=True,
            )
        )

    binding = owner.resolve_selected_custody_binding(record_id)
    scope = InstitutionalEventScope(
        tenant_id=_TENANT,
        cell_id=case.cell_id,
        case_id=record_id,
        policy_ref=ArtifactRef.model_validate(input_for("fixture.policy_basis").model_dump()),
        action_id="funding-review",
        jurisdiction="test-jurisdiction",
        territory="test-territory",
        population="selected-program",
        purpose="signature-custody",
        recipient="public",
    )
    member = PublishedSignatureMember(
        binding=binding,
        event_scope=scope,
        mandatory_source_id="policy-register",
        mandatory_basis_ref=input_for("fixture.observation_basis"),
        minimum_source_sequence=3,
        obligation_ref=input_for("fixture.public_signature_obligation"),
        original_owner_id=_OLD,
    )
    profile = ObservationProfile(
        profile_id=record_id,
        tenant_id=_TENANT,
        cell_id=case.cell_id,
        audience=scope.audience,
        readers=(_OLD, _NEW),
        operators=(_OLD, _NEW),
        snapshots=(input_for("fixture.observation_snapshot"),),
        sources=(
            ObservationBasis(
                source_id=member.mandatory_source_id,
                basis_ref=member.mandatory_basis_ref,
                requested_through=member.minimum_source_sequence,
            ),
        ),
        custody_obligation_refs=(member.obligation_ref,),
        paid_limit_usd=_LIMIT,
        protected_reserve_usd=reserve,
        fixed_check_price_usd=_PRICE,
    )
    provider = _IndependentProvider(clock, positions)
    profile_provider = provider.provider()
    schedule_path, ledger_path = root / "schedule.sqlite3", root / "ledger.json"
    service = ObservationLifecycleService(
        schedule_path=schedule_path,
        ledger_path=ledger_path,
        store=store,
        profile=profile,
        provider=profile_provider,
        clock=clock.read,
    )
    service.revise(
        _actor(case.cell_id),
        record_id,
        ObservationRevisionCommand(
            command_id="original-watch",
            expected_revision=0,
            mode="watch",
            snapshot_ref=profile.snapshots[0],
            source_ids=(member.mandatory_source_id,),
            start_at=initial_cut,
            end_at=initial_cut + timedelta(minutes=2),
            cadence_seconds=60,
        ),
    )
    intake = InstitutionalIntakeFixture(
        store, scope, start=binding.published_at - timedelta(seconds=1)
    )
    issuer = intake.add_source("duties", permissions=("duty_transferred",))
    issuer.seal(initial_cut)
    intake_ref, event_trust = intake.publish(initial_cut, as_of=initial_cut)
    source = SignatureCustodySource(
        record_id=record_id,
        schedule_path=str(schedule_path),
        ledger_path=str(ledger_path),
        profile=profile,
        provider_account=profile_provider.account_id,
        provider_public_key=profile_provider.verification_key.hex(),
        reader_id=_OLD,
        plan_id=record_id,
        intake_ref=_selected(intake_ref),
        event_trust=event_trust,
        review_cost_usd=Decimal("1.00"),
    )
    return _Subject(member, source, intake, service, provider)


def _check(subject: _Subject, command_id: str):
    return subject.service.recheck(
        _actor(subject.member.event_scope.cell_id),
        subject.member.binding.record_id,
        ObservationRecheckCommand(
            command_id=command_id,
            expected_revision=1,
            source_id=subject.member.mandatory_source_id,
        ),
    )


def _get(client: TestClient, record_id: str) -> dict[str, object]:
    response = client.get(_PUBLIC_GET, params={"record_id": record_id})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


@pytest.mark.parametrize("reserve", [Decimal("2.00"), Decimal("0.25")])
def test_two_public_releases_keep_exact_history_across_gap_expiry_and_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reserve: Decimal,
) -> None:
    """Exercise a real read-only public result, complete census, and replayed custody charge."""
    base = datetime.now(UTC) + timedelta(hours=1)
    clock = _Clock(base + timedelta(seconds=1))

    class IssuanceClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at.replace(tzinfo=None) if tz is None else clock.at.astimezone(tz)

    monkeypatch.setattr(governed_public_record, "datetime", IssuanceClock)
    monkeypatch.setattr(public_decisions, "datetime", IssuanceClock)
    store = FileSystemCAS(tmp_path / "custody-cas")
    selected: dict[str, object] = {}

    def public_reader(
        binding: GovernedPublicCustodyBinding,
    ) -> GovernedPublicSignatureObservation | None:
        if not selected:
            return None
        return make_public_signature_observation_reader(
            store,
            lambda: selected["ref"],
            trust=selected["trust"],
        )(binding)

    catalog_source = build_isolated_candidate_catalog(tmp_path)
    first = _build_publication_case(tmp_path / "initial", monkeypatch, catalog_source)
    first_alias = {"alias": "initial-policy-record"}
    second_alias = {"alias": "independent-policy-record"}
    alias_path = public_decisions.PUBLIC_DECISION_INDEX_PATH
    _prepare_and_authorize(first, discoverable_alias=first_alias["alias"])
    with _public_client(first, public_reader) as (first_http, first_owner):
        first_id, first_issued = _issue_and_read(first, first_http)
        clock.at = base + timedelta(seconds=4)
        second = _build_publication_case(tmp_path / "independent", monkeypatch, catalog_source)
        _prepare_and_authorize(second, discoverable_alias=second_alias["alias"])
        with _public_client(second, public_reader) as (second_http, second_owner):
            second_id, second_issued = _issue_and_read(second, second_http)
            assert first_http.get(alias_path, params=first_alias).json()["record_id"] == first_id
            assert second_http.get(alias_path, params=second_alias).json()["record_id"] == second_id
            binding = first_owner.resolve_selected_custody_binding(first_id)
            # Straddle the actual signed review boundary. The second mandate
            # was issued later and remains current throughout the handoff.
            late = binding.published_at + timedelta(seconds=binding.staleness_after_seconds)
            early = late - timedelta(seconds=1)
            assert clock.at < early
            clock.at = early - timedelta(seconds=1)
            first_subject = _subject(
                store,
                tmp_path / "first-watch",
                first,
                first_owner,
                first_id,
                clock,
                early,
                positions=((1,), (3,)),
                reserve=reserve,
            )
            second_subject = _subject(
                store,
                tmp_path / "independent-watch",
                second,
                second_owner,
                second_id,
                clock,
                early,
                positions=((1, 2, 3),),
                reserve=Decimal("2.00"),
            )
            operator_key, independent_key = KeyPair.generate(), KeyPair.generate()
            operator_signer = Ed25519Signer(operator_key.private_key)
            members = (first_subject.member, second_subject.member)
            assert early < members[0].review_due_at == late < members[1].review_due_at
            operator_inventory = PublishedSignatureInventory(
                cohort_id="bounded-local-releases",
                role="operator",
                signer_id="local-publication-operator",
                captured_at=early,
                members=members,
            )
            issuer_inventory = PublishedSignatureInventory(
                cohort_id="bounded-local-releases",
                role="independent_issuer",
                signer_id="independent-issuance-registry",
                captured_at=early,
                members=tuple(reversed(members)),
            )
            operator_ref = persist_published_signature_inventory(
                store,
                operator_inventory,
                operator_signer,
                operators=(first_owner, second_owner),
            )
            issuer_ref = persist_published_signature_inventory(
                store,
                issuer_inventory,
                Ed25519Signer(independent_key.private_key),
            )
            trust = PublishedSignatureCurrentnessTrust(
                cohort_id=issuer_inventory.cohort_id,
                operator_id=operator_inventory.signer_id,
                operator_public_key_pem=operator_key.public_pem().decode(),
                issuer_id=issuer_inventory.signer_id,
                issuer_public_key_pem=independent_key.public_pem().decode(),
                issuer_inventory_ref=_selected(issuer_ref),
                sources=(first_subject.at(early), second_subject.at(early)),
            )
            request = PublishedSignatureCurrentnessRequest(
                operator_inventory_ref=_selected(operator_ref),
                issuer_inventory_ref=_selected(issuer_ref),
                as_of=early,
            )
            clock.at = early
            _check(second_subject, "independent-first-receipt")
            selected.update(
                ref=execute_published_signature_currentness(store, request, trust=trust),
                trust=trust,
            )
            first_before = _get(first_http, first_id)
            second_before = _get(second_http, second_id)
            assert first_before["signature_window"]["status"] == "within_signed_window"
            assert first_before["signature_window"]["custody_disposition"] == "review_required"
            assert first_before["cryptographic_signature"] == "valid"
            assert first_before["public_document_digest"] == first_issued["public_document_digest"]
            assert first_http.get(alias_path, params=first_alias).status_code == 404
            assert second_before["signature_window"]["custody_disposition"] == "monitored"
            assert second_http.get(alias_path, params=second_alias).json()["record_id"] == second_id
            assert (
                read_published_signature_obligation(
                    store,
                    request,
                    first_id,
                    scope=_actor(first.cell_id),
                    trust=trust,
                ).owner_id
                == _OLD
            )
            with pytest.raises(PermissionError, match="signature_custody_duty_unappointed"):
                read_published_signature_obligation(
                    store,
                    request,
                    first_id,
                    scope=_actor(first.cell_id, _NEW),
                    trust=trust,
                )

            omitted = first_subject.member.binding.model_copy(
                update={"record_id": "gpr_" + "x" * 32}
            )
            substituted = first_subject.member.model_copy(update={"binding": omitted})
            false_inventory = operator_inventory.model_copy(
                update={"members": (substituted, members[1])}
            )
            with pytest.raises(ValueError, match="native_operator_denominator_mismatch"):
                persist_published_signature_inventory(
                    store,
                    false_inventory,
                    operator_signer,
                    operators=(first_owner, second_owner),
                )
            # Simulate a signed but defective operator snapshot outside the native producer.
            false_ref = _put(store, false_inventory, _INVENTORY, _inventory_refs(false_inventory))
            store.sign_artifact(
                false_ref, operator_signer, signer_identity=operator_inventory.signer_id
            )
            false_request = request.model_copy(
                update={"operator_inventory_ref": _selected(false_ref)}
            )
            false_result = read_published_signature_currentness(
                store,
                execute_published_signature_currentness(store, false_request, trust=trust),
                trust=trust,
            )
            assert false_result.census_status == "limited"
            assert false_result.operator_record_ids and len(false_result.operator_record_ids) == 2
            assert len(false_result.issuer_record_ids) == 2
            assert false_result.missing_record_ids == (first_id,)
            assert false_result.extra_record_ids == (omitted.record_id,)
            assert false_result.members == ()
            assert _get(first_http, first_id)["cryptographic_signature"] == "valid"

            clock.at = late
            for index in (1, 1, 1, 2, 2, 3, 3):
                watch = _check(first_subject, f"recheck-{index}")
            assert watch.status == "budget_exhausted"
            assert watch.accounting.spent_usd == _LIMIT
            assert watch.accounting.pending_usd == 0
            assert len(first_subject.provider.delivered) == 2
            [source] = watch.source_progress
            assert source.verified_through == 1 and source.requested_through == 3 and source.has_gap
            assert source.latest_receipt_ref is not None
            assert any(
                operation.receipt_ref == source.latest_receipt_ref and operation.status == "settled"
                for operation in watch.operations
            )

            emitter = first_subject.intake.sources["duties"]
            transfer_at = late - timedelta(milliseconds=500)
            fact = emitter.act(
                transfer_at,
                decision="duty_transferred",
                from_owner=_OLD,
                to_owner=_NEW,
            )
            transfer_ref = emitter.record(fact, received_at=transfer_at)
            emitter.seal(late)
            second_subject.intake.sources["duties"].seal(late)
            trust = trust.model_copy(
                update={
                    "sources": (first_subject.at(late), second_subject.at(late)),
                }
            )
            request = request.model_copy(update={"as_of": late})
            old_scope = _actor(first.cell_id)
            successor_scope = _actor(first.cell_id, _NEW)
            for rejected_scope in (old_scope, replace(successor_scope, cell_id=second.cell_id)):
                with pytest.raises(PermissionError, match="signature_custody_duty_unappointed"):
                    record_published_signature_reaction(
                        store,
                        request,
                        first_id,
                        scope=rejected_scope,
                        trust=trust,
                        now=late,
                    )
            assert first_subject.service.read(old_scope, first_id).custody_reactions == ()
            obligation = read_published_signature_obligation(
                store,
                request,
                first_id,
                scope=successor_scope,
                trust=trust,
            )
            assert obligation.owner_id == _NEW and obligation.transfer_event_refs == (transfer_ref,)
            assert obligation.obligation_ref == first_subject.member.obligation_ref
            covered = record_published_signature_reaction(
                store,
                request,
                first_id,
                scope=successor_scope,
                trust=trust,
                now=late,
            )
            replay = record_published_signature_reaction(
                store,
                request,
                first_id,
                scope=successor_scope,
                trust=trust,
                now=late,
            )
            assert covered == replay
            result = read_published_signature_currentness(store, covered, trust=trust)
            assert result.census_status == "reconciled"
            rows = {item.binding.record_id: item for item in result.members}
            signature = rows[first_id]
            assert signature.source_cursor == 1 and signature.window == "review_due"
            assert (
                signature.coverage == "gap"
                and signature.latest_provider_receipt_ref == source.latest_receipt_ref
            )
            assert signature.ordinary_spent_usd == signature.ordinary_limit_usd == _LIMIT
            assert len(first_subject.provider.delivered) == 2
            assert rows[second_id].disposition == "monitored"
            if reserve >= Decimal("1.00"):
                assert signature.disposition == "protected_review_recorded"
                [charge] = first_subject.service.read(successor_scope, first_id).custody_reactions
                assert signature.protected_receipt_ref == charge.receipt_ref
                assert charge.receipt.cost_usd == Decimal("1.00")
                assert signature.protected_available_usd == reserve - charge.receipt.cost_usd
            else:
                assert signature.disposition == "review_required"
                assert "protected_reserve_insufficient" in signature.reason_codes
                assert signature.protected_receipt_ref is None
                assert signature.protected_available_usd == reserve

            selected.update(ref=covered, trust=trust)
            first_after = _get(first_http, first_id)
            second_after = _get(second_http, second_id)
            assert first_after["signature_window"]["status"] == "review_due"
            assert first_after["signature_window"]["observation_coverage"] == "gap"
            assert first_after["signature_window"]["custody_disposition"] == signature.disposition
            for before, after, issued in (
                (first_before, first_after, first_issued),
                (second_before, second_after, second_issued),
            ):
                for key in ("promoted_record", "public_document_digest", "public_document"):
                    assert before[key] == after[key] == issued[key]
                assert before["dimensions"] == after["dimensions"]
                assert after["dimensions"]["current_authority"] == "not_established"
            assert (
                second_before["signature_window"]["status"]
                == second_after["signature_window"]["status"]
            )
            assert (
                second_before["signature_window"]["custody_disposition"]
                == second_after["signature_window"]["custody_disposition"]
            )
            (tmp_path / "signature-request.json").write_text(request.model_dump_json(indent=2))
            (tmp_path / "signature-trust.json").write_text(trust.model_dump_json(indent=2))
            (tmp_path / "signature-result-ref.json").write_text(covered.model_dump_json(indent=2))
            (tmp_path / "signature-audit.json").write_text(result.model_dump_json(indent=2))
            (tmp_path / "signature-denominator-counterexample.json").write_text(
                false_result.model_dump_json(indent=2)
            )
            (tmp_path / "signature-public-reads.json").write_text(
                json.dumps(
                    {
                        "affected_before": first_before,
                        "affected_after": first_after,
                        "independent_before": second_before,
                        "independent_after": second_after,
                    },
                    indent=2,
                )
            )
