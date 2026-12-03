"""Read scoped observation editions and reconcile charges through the native Runtime."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactTenantContextInfo,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    read_core_json_artifact,
)
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.security import AccessScope
from polisyos.runtime.http import dev_identity_middleware
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.container import RuntimeContainerOverrides
from polisyos.runtime.http.security import build_fixture_identity_claims
from polisyos.runtime.http.services.control.observation_lifecycle import (
    ObservationBasis,
    ObservationCustodyCapacityError,
    ObservationLifecycleRead,
    ObservationLifecycleService,
    ObservationProfile,
    ObservationProvider,
    ObservationProviderCharge,
    SignedObservationCharge,
)

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx import Response

    from polisyos.core.artifacts import ReadOnlyFileSystemCAS
    from polisyos.runtime.http.services.control.observation_lifecycle import ObservationIntent

_REPO = Path(__file__).resolve().parents[4]
_PLAN = "municipal-publication-watch"
_API = f"/api/v1/control/observation-lifecycle/{_PLAN}"
_ACCOUNT = "independent-fixture-account"
_PRICE = Decimal("0.125")
_START = datetime(2026, 3, 4, 12, tzinfo=UTC)
_BUDGET = Decimal("0.500")
_RESERVE = Decimal("0.750")


@dataclass
class _Clock:
    now: datetime = _START

    def __call__(self) -> datetime:
        return self.now


class _IndependentAccount:
    """Run the test provider with a separate transaction book and an issuer-only key."""

    def __init__(self, path: Path, clock: _Clock) -> None:
        self.path = path
        self.clock = clock
        self.key = Ed25519PrivateKey.generate()
        self.hold = False
        self.invalid_signature = False
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute(
                "CREATE TABLE transactions (event_id TEXT PRIMARY KEY, receipt TEXT NOT NULL)"
            )

    def provider(self) -> ObservationProvider:
        return ObservationProvider(
            _ACCOUNT,
            self.key.public_key().public_bytes_raw(),
            self.dispatch,
            self.receipt_for,
        )

    def dispatch(self, intent: ObservationIntent) -> SignedObservationCharge:
        charge = ObservationProviderCharge(
            event_id=intent.event_id,
            intent_sha256=intent.digest,
            checked_at=self.clock(),
            transaction_id=f"transaction-{len(self.statement()) + 1}",
            charged_usd=_PRICE,
            observed_sequences=(1, 3) if intent.basis.source_id == "a" else (1, 2, 3),
        )
        receipt = SignedObservationCharge(
            charge=charge,
            signature=self.key.sign(charge.signature_payload()).hex(),
        )
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute(
                "INSERT INTO transactions VALUES (?, ?)",
                (intent.event_id, receipt.model_dump_json()),
            )
        if self.hold:
            raise TimeoutError("independent provider committed before response")
        return receipt

    def receipt_for(self, intent: ObservationIntent) -> SignedObservationCharge | None:
        if self.hold:
            return None
        receipt = next(
            (row for row in self.statement() if row.charge.event_id == intent.event_id), None
        )
        if receipt is None:
            return None
        if self.invalid_signature:
            return receipt.model_copy(update={"signature": "00" * 64})
        return receipt

    def statement(self) -> tuple[SignedObservationCharge, ...]:
        with closing(sqlite3.connect(self.path)) as database:
            return tuple(
                SignedObservationCharge.model_validate_json(value)
                for (value,) in database.execute("SELECT receipt FROM transactions ORDER BY rowid")
            )


def _app(root: Path, service: ObservationLifecycleService) -> FastAPI:
    return create_runtime_api_app(
        cas_root=root / "cas",
        core_runs_root=root / "runs",
        repo_root=_REPO,
        allow_fixture_identity=True,
        container_overrides=RuntimeContainerOverrides(observation_lifecycle_service=service),
    )


def _config(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(root / "control.sqlite3"),
        "POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE": "1",
        "POLISYOS_CACHE_HOME": str(root / "cache"),
        "POLISYOS_LLM_SIMULATION_MODE": "1",
        "POLISYOS_LLM_GATEWAY_BASE_URL": "http://127.0.0.1:1/v1",
        "POLISYOS_LLM_GATEWAY_API_KEY": "watch-test-local",
    }.items():
        monkeypatch.setenv(key, value)


def _report(response: Response) -> ObservationLifecycleRead:
    assert response.status_code == 200, response.text
    return ObservationLifecycleRead.model_validate_json(response.text)


def _put(store: FileSystemCAS, tag: str, tenant: ArtifactTenantContextInfo) -> SelectedArtifactRef:
    ref = store.put_json(
        {"selection": tag},
        PutOptions(
            kind="test.observation-selected-input",
            schema=SchemaInfo(name="test.observation-selected-input", version="1.0"),
            media_type="application/json",
            producer=ProducerInfo(component="test.observation-selection", version="1.0"),
            tenant_context=tenant,
        ),
        return_selected_profile=True,
    )
    return SelectedArtifactRef.model_validate(ref.model_dump(mode="python"))


def _runtime_revision(
    client: TestClient,
    snapshot: SelectedArtifactRef,
    *,
    prior: int,
    mode: str,
    sources: tuple[str, ...],
    window: tuple[datetime, datetime, int] | None = None,
) -> ObservationLifecycleRead:
    command = {
        "command_id": f"rev-{prior}-{mode}",
        "expected_revision": prior,
        "mode": mode,
        "snapshot_ref": snapshot.model_dump(mode="json"),
        "source_ids": sources,
    }
    if window is not None:
        begin, end, cadence = window
        command.update(start_at=begin.isoformat(), end_at=end.isoformat(), cadence_seconds=cadence)
    return _report(client.post(f"{_API}/revisions", json=command))


def _service(
    root: Path,
    store: FileSystemCAS | ReadOnlyFileSystemCAS,
    profile: ObservationProfile,
    provider: ObservationProvider,
    clock: _Clock,
) -> ObservationLifecycleService:
    return ObservationLifecycleService(
        schedule_path=root / "observation.sqlite3",
        ledger_path=root / "operator-budget.json",
        store=store,
        profile=profile,
        provider=provider,
        clock=clock,
    )


def _cold_read(
    root: Path,
    provider: ObservationProvider,
    profile: ObservationProfile,
    clock: _Clock,
    label: str,
) -> tuple[ObservationLifecycleRead, ...]:
    (root / "reader-profile.json").write_text(profile.model_dump_json(), encoding="utf-8")
    (root / "receipt-verifier.txt").write_text(provider.verification_key.hex(), encoding="utf-8")
    output = root / f"{label}.json"
    process = subprocess.run(
        [
            sys.executable,
            "-B",
            str(Path(__file__).resolve()),
            str(root),
            clock().isoformat(),
            str(output),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert process.returncode == 0, process.stderr
    state = output.read_text(encoding="utf-8")
    return tuple(ObservationLifecycleRead.model_validate(item) for item in json.loads(state))


def _read_retained(root: Path, time: datetime, output: Path) -> None:
    profile = ObservationProfile.model_validate_json(
        (root / "reader-profile.json").read_text(encoding="utf-8")
    )
    public_key = bytes.fromhex((root / "receipt-verifier.txt").read_text(encoding="utf-8"))
    provider = ObservationProvider.read_only(account_id=_ACCOUNT, verification_key=public_key)
    store = FileSystemCAS.open_existing_read_only(root / "cas")
    service = _service(root, store, profile, provider, _Clock(time))
    with TestClient(_app(root, service)) as client:
        previous = client.get(_API, params={"revision": 1})
        current = client.get(_API)
        assert previous.headers["Cache-Control"] == current.headers["Cache-Control"] == "no-store"
        assert client.post(f"{_API}/advance").status_code == 403
    output.write_text(
        json.dumps(
            [_report(previous).model_dump(mode="json"), _report(current).model_dump(mode="json")],
            indent=2,
        ),
        encoding="utf-8",
    )


def test_native_watch_modes_keep_pending_charge_history_and_protected_reaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch)
    clock = _Clock()
    account = _IndependentAccount(tmp_path / "independent-provider.sqlite3", clock)
    provider = account.provider()
    store = FileSystemCAS(tmp_path / "cas")
    actor = build_fixture_identity_claims()
    tenant = ArtifactTenantContextInfo(tenant_id=actor.tenant_id, cell_id=actor.cell_id)
    first, second, obligation, reaction, extra_reaction = (
        _put(store, tag, tenant)
        for tag in (
            "archived-snapshot",
            "revised-snapshot",
            "public-obligation",
            "reaction",
            "extra",
        )
    )
    profile = ObservationProfile(
        profile_id="municipal-watch-fixture",
        tenant_id=actor.tenant_id,
        cell_id=actor.cell_id,
        audience="selected-operator-audience",
        readers=(actor.sub, "selected-history-reader"),
        operators=(actor.sub,),
        snapshots=(first, second),
        sources=tuple(
            ObservationBasis(
                source_id=name, basis_ref=_put(store, name, tenant), requested_through=3
            )
            for name in ("a", "b", "c")
        ),
        custody_obligation_refs=(obligation,),
        paid_limit_usd=_BUDGET,
        protected_reserve_usd=_RESERVE,
        fixed_check_price_usd=_PRICE,
    )
    service = _service(tmp_path, store, profile, provider, clock)
    scope = AccessScope.from_user_claims(actor)
    with TestClient(_app(tmp_path, service)) as client:
        snapshot = _runtime_revision(client, first, prior=0, mode="snapshot", sources=("a", "b"))
        assert snapshot.snapshot_ref == first and snapshot.mode == "snapshot"
        assert snapshot.recipients == (actor.sub, "selected-history-reader")
        assert snapshot.paid_future_operations == snapshot.paid_future_price_usd == 0

        command = {"command_id": "explicit-one-off", "expected_revision": 1, "source_id": "a"}
        headers = {"X-Idempotency-Key": "legacy-key-must-not-bypass-owner"}
        check = _report(client.post(f"{_API}/rechecks", json=command, headers=headers))
        repeated = _report(client.post(f"{_API}/rechecks", json=command, headers=headers))
        assert check == repeated
        assert check.mode == "snapshot" and check.paid_future_operations == 0
        assert check.accounting.spent_usd == _PRICE and len(account.statement()) == 1
        with monkeypatch.context() as other:
            other.setattr(
                dev_identity_middleware,
                "build_fixture_identity_claims",
                lambda: actor.model_copy(update={"sub": "same-tenant-other-analyst"}),
            )
            assert client.post(f"{_API}/rechecks", json=command, headers=headers).status_code == 403
            assert client.get(_API).status_code == 403
            other.setattr(
                dev_identity_middleware,
                "build_fixture_identity_claims",
                lambda: actor.model_copy(update={"sub": "selected-history-reader"}),
            )
            assert _report(client.get(_API, params={"revision": 1})).snapshot_ref == first
            assert client.post(f"{_API}/rechecks", json=command, headers=headers).status_code == 403
        assert len(account.statement()) == 1

        window = (_START + timedelta(minutes=1), _START + timedelta(minutes=26), 600)
        watch = _runtime_revision(
            client, first, prior=1, mode="watch", sources=("a", "b"), window=window
        )
        assert len([row for row in watch.operations if row.status == "scheduled"]) == 6
        assert watch.paid_future_operations == 3 and watch.paid_future_price_usd == 3 * _PRICE
        clock.now = window[0]
        account.hold = True
        held = _report(client.post(f"{_API}/advance"))
        (held_operation,) = (row for row in held.operations if row.status == "awaiting_receipt")
        assert held.accounting.spent_usd == _PRICE and held.accounting.pending_usd == _PRICE
        assert held.accounting.protected_available_usd == _RESERVE
        assert _report(client.post(f"{_API}/advance")) == held
        assert len(account.statement()) == 2
        old, freshly_held = _cold_read(tmp_path, provider, profile, clock, "pending-cold-reader")
        assert old.snapshot_ref == first and old.historical
        assert freshly_held == held
        assert len(account.statement()) == 2

        revised_window = (_START + timedelta(minutes=4), _START + timedelta(minutes=21), 300)
        revised = _runtime_revision(
            client, second, prior=2, mode="watch", sources=("a", "c"), window=revised_window
        )
        assert revised.plan_id == watch.plan_id and revised.edition_ref != watch.edition_ref
        assert (revised.start_at, revised.end_at, revised.cadence_seconds) == revised_window
        assert [basis.source_id for basis in revised.basis] == ["a", "c"]
        assert (
            sum(row.cancellation_reason == "superseded_edition" for row in revised.operations) == 5
        )
        assert revised.paid_future_operations == 0 and len(account.statement()) == 2

        account.hold = False
        account.invalid_signature = True
        invalid = _report(client.post(f"{_API}/advance"))
        assert invalid == revised and len(account.statement()) == 2
        account.invalid_signature = False
        reconciled = _report(client.post(f"{_API}/advance"))
        assert reconciled.accounting.pending_usd == 0
        assert reconciled.accounting.spent_usd == 2 * _PRICE
        assert reconciled.paid_future_operations == 2
        assert len(account.statement()) == 2
        (settled,) = (
            row
            for row in reconciled.operations
            if row.intent.event_id == held_operation.intent.event_id
        )
        assert settled.status == "settled" and settled.receipt_ref is not None
        selected_receipt = SignedObservationCharge.model_validate(
            read_core_json_artifact(store, settled.receipt_ref).value
        )
        assert selected_receipt == account.statement()[1]

        clock.now = revised_window[0]
        exhausted = _report(client.post(f"{_API}/advance"))
        assert exhausted.status == "budget_exhausted" and exhausted.accounting.spent_usd == _BUDGET
        assert exhausted.paid_future_operations == exhausted.paid_future_price_usd == 0
        clock.now += timedelta(minutes=5)
        assert _report(client.post(f"{_API}/advance")).accounting.spent_usd == _BUDGET
        assert len(account.statement()) == 4
        progress = {item.source_id: item for item in exhausted.source_progress}
        assert progress["a"].verified_through == 1 and progress["a"].has_gap
        assert progress["a"].latest_receipt_ref is not None
        assert progress["c"].verified_through == 3 and not progress["c"].has_gap

        closed = _runtime_revision(client, second, prior=3, mode="closed", sources=("a", "c"))
        assert closed.status == "closed" and closed.paid_future_operations == 0
        assert sum(row.cancellation_reason == "closed" for row in closed.operations) == 6
        assert closed.custody_obligation_refs == (obligation,)
        assert closed.accounting.protected_available_usd == _RESERVE
        assert (
            client.post(
                f"{_API}/rechecks",
                json=command | {"command_id": "closed-recheck", "expected_revision": 4},
            ).status_code
            == 409
        )
        assert len(account.statement()) == 4

        charge = {
            "obligation_ref": obligation,
            "reaction_ref": reaction,
            "cost_usd": Decimal("0.25"),
        }
        reaction_read = service.record_custody_reaction(scope, _PLAN, **charge)
        repeated_reaction = service.record_custody_reaction(scope, _PLAN, **charge)
        assert reaction_read == repeated_reaction
        with pytest.raises(ObservationCustodyCapacityError, match="reserve_exhausted"):
            service.record_custody_reaction(
                scope,
                _PLAN,
                obligation_ref=obligation,
                reaction_ref=extra_reaction,
                cost_usd=Decimal("0.625"),
            )
        (custody,) = reaction_read.custody_reactions
        assert (
            custody.receipt.obligation_ref == obligation
            and custody.receipt.reaction_ref == reaction
        )
        assert repeated_reaction.accounting.protected_available_usd == Decimal("0.50")
        assert _report(client.get(_API)) == reaction_read

    retained = (account.path, tmp_path / "observation.sqlite3", tmp_path / "operator-budget.json")
    digests = {path.name: sha256(path.read_bytes()).hexdigest() for path in retained}
    historical, cold_closed = _cold_read(tmp_path, provider, profile, clock, "closed-cold-reader")
    assert digests == {path.name: sha256(path.read_bytes()).hexdigest() for path in retained}
    assert cold_closed == reaction_read
    assert historical.snapshot_ref == first and historical.edition_ref == snapshot.edition_ref
    assert historical.historical and historical.mode == "snapshot"
    assert historical.paid_future_operations == historical.paid_future_price_usd == 0
    assert read_core_json_artifact(store, historical.snapshot_ref).value == {
        "selection": "archived-snapshot"
    }
    independent = account.statement()
    actually_charged = {row.charge.event_id: row.charge.charged_usd for row in independent}
    assert sum(actually_charged.values()) == cold_closed.accounting.spent_usd
    assert actually_charged == {
        row.intent.event_id: row.actually_charged_usd
        for row in cold_closed.operations
        if row.status == "settled"
    }
    proof = {
        "independent_provider_account": [row.model_dump(mode="json") for row in independent],
        "native_observation_states": {
            label: report.model_dump(mode="json")
            for label, report in (
                ("snapshot", snapshot),
                ("recheck", check),
                ("watch", watch),
                ("pending_cold_reader", freshly_held),
                ("revised_watch", revised),
                ("invalid_receipt", invalid),
                ("reconciled", reconciled),
                ("cap_reached", exhausted),
                ("historical_cold_reader", historical),
                ("closed_cold_reader", cold_closed),
            )
        },
        "unchanged_after_cold_read": digests,
    }
    (tmp_path / "l09-03-native-observation-proof.json").write_text(
        json.dumps(proof, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    _read_retained(Path(sys.argv[1]), datetime.fromisoformat(sys.argv[2]), Path(sys.argv[3]))
