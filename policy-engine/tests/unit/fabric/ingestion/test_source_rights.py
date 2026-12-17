"""Verify signed source grants bind exact external model recipients."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from polisyos.core.canon import to_canonical_bytes
from polisyos.core.security import AccessScope, PIIAccessLevel, PolicyOSRole
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceAccessRefusal,
    SourceDateWindow,
    SourceEffect,
    SourceHolder,
    SourceModelRecipient,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
    SourceUseRevocation,
)

_TENANT = "tenant-a"
_CELL = "cell-a"
_SUBJECT = "subject-a"
_SOURCE_DIGEST = "sha256:" + "a" * 64


def _material() -> tuple[
    SourceHolder,
    SourceRecipient,
    AccessScope,
    Ed25519PrivateKey,
    SourceModelRecipient,
    SourceModelRecipient,
]:
    holder = SourceHolder(issuer_id="holder-a", tenant_id="tenant-holder", cell_id="cell-holder")
    recipient = SourceRecipient(tenant_id=_TENANT, cell_id=_CELL, subject=_SUBJECT)
    scope = AccessScope(
        tenant_id=_TENANT,
        cell_id=_CELL,
        principal_type="user",
        user_sub=_SUBJECT,
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.HIGH,
        mfa_verified=True,
    )
    key = Ed25519PrivateKey.generate()
    first = SourceModelRecipient(
        provider="provider-a",
        model="model-a",
        url="https://models.example.test/v1/chat/completions",
    )
    second = SourceModelRecipient(
        provider="provider-b",
        model="model-b",
        url="https://backup.example.test/v1/chat/completions",
    )
    return holder, recipient, scope, key, first, second


def _grant(
    *,
    grant_id: str,
    holder: SourceHolder,
    recipient: SourceRecipient,
    model_recipients: tuple[SourceModelRecipient, ...] = (),
    effects: tuple[SourceEffect, ...] = ("read", "model", "derive"),
) -> SourceUseGrant:
    now = datetime.now(UTC)
    request = SourceUseRequest(
        grant_id=grant_id,
        source_id="source-a",
        source_sha256=_SOURCE_DIGEST,
        purpose="research",
        audience="policy-analysis",
        window=SourceDateWindow(start=date(2026, 1, 1), end=date(2026, 12, 31)),
    )
    return SourceUseGrant(
        **request.model_dump(mode="python"),
        holder=holder,
        recipient=recipient,
        effects=effects,
        model_recipients=model_recipients,
        rights_revision=1,
        legal_profile="local-training",
        storage_profile="synthetic",
        issued_at=now - timedelta(minutes=2),
        effective_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
    )


def _journal(path: Path, holder: SourceHolder, key: Ed25519PrivateKey) -> SourceRightsJournal:
    public_key = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return SourceRightsJournal(path, holder_keys={holder: public_key})


def _issue(journal: SourceRightsJournal, grant: SourceUseGrant, key: Ed25519PrivateKey) -> str:
    signed = SignedSourceUseGrant(
        grant=grant,
        signature=key.sign(grant.signature_payload()).hex(),
    )
    return journal.issue(signed)


def _hold(
    journal: SourceRightsJournal,
    scope: AccessScope,
    grant_ids: tuple[str, ...],
    model_recipient: SourceModelRecipient | None,
) -> None:
    with journal.hold_source_currentness(
        grant_ids,
        scope=scope,
        required_effects=("read", "model", "derive"),
        purpose="research",
        audience="policy-analysis",
        model_recipient=model_recipient,
    ):
        pass


def test_source_model_recipient_requires_an_exact_physical_http_route() -> None:
    holder, recipient, _scope, _key, _route, _other_route = _material()
    route = SourceModelRecipient(
        provider="provider-a",
        model="vendor/model-v1",
        url="https://models.example.test/v1/chat/completions",
    )
    assert route.model == "vendor/model-v1"
    assert route.url.endswith("/v1/chat/completions")

    for url in (
        "file:///tmp/model",
        "https:///missing-host",
        "https://user:password@models.example.test/v1",
        "https://models.example.test/v1#fragment",
        "https://models.example.test:70000/v1",
    ):
        with pytest.raises(ValidationError, match="source_model_recipient_url_invalid"):
            SourceModelRecipient(provider="provider-a", model="model-a", url=url)

    with pytest.raises(ValidationError, match="source_model_recipient_identity_invalid"):
        SourceModelRecipient(provider="provider-a ", model="model-a", url=route.url)
    with pytest.raises(ValidationError):
        SourceModelRecipient(provider=1, model="model-a", url=route.url)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SourceModelRecipient(
            provider="provider-a", model="model-a", url="https://models.example.test/v1#"
        )
    with pytest.raises(ValidationError, match="source_grant_model_recipients_repeat"):
        _grant(
            grant_id="duplicate-models",
            holder=holder,
            recipient=recipient,
            model_recipients=(route, route),
        )
    with pytest.raises(ValidationError, match="source_grant_model_effect_required"):
        _grant(
            grant_id="model-effect-required",
            holder=holder,
            recipient=recipient,
            model_recipients=(route,),
            effects=("read",),
        )


def test_empty_model_recipients_preserve_historical_v1_signed_bytes(tmp_path: Path) -> None:
    holder, recipient, _scope, key, route, _other_route = _material()
    current = _grant(
        grant_id="legacy-grant",
        holder=holder,
        recipient=recipient,
    )
    legacy_payload = current.model_dump(mode="json")
    legacy_payload.pop("model_recipients", None)
    legacy = SourceUseGrant.model_validate_json(json.dumps(legacy_payload))

    expected = b"polisyos.fabric.source-use-grant.v1\0" + to_canonical_bytes(legacy_payload)
    assert legacy.model_recipients == ()
    assert legacy.signature_payload() == expected
    assert "model_recipients" not in legacy.model_dump(mode="json")

    signed = SignedSourceUseGrant(
        grant=legacy,
        signature=key.sign(expected).hex(),
    )
    journal = _journal(tmp_path / "rights.sqlite3", holder, key)
    first = journal.issue(signed)
    expected_event_digest = (
        "sha256:"
        + sha256(
            to_canonical_bytes(
                {"grant": legacy.model_dump(mode="json"), "signature": signed.signature}
            )
        ).hexdigest()
    )
    assert first == expected_event_digest
    assert journal.issue(signed) == first
    assert journal.current_head("legacy-grant").status == "current"

    changed = _grant(
        grant_id="legacy-grant-with-route",
        holder=holder,
        recipient=recipient,
        model_recipients=(route,),
    )
    assert changed.signature_payload() != expected
    assert (
        route.model_dump(mode="json")
        in json.loads(changed.signature_payload().split(b"\0", 1)[1])["model_recipients"]
    )


def test_each_source_grant_must_name_the_exact_model_recipient(tmp_path: Path) -> None:
    holder, recipient, scope, key, route, other_route = _material()
    journal = _journal(tmp_path / "rights.sqlite3", holder, key)
    grant_a = _grant(
        grant_id="grant-a",
        holder=holder,
        recipient=recipient,
        model_recipients=(route,),
    )
    grant_b = _grant(
        grant_id="grant-b",
        holder=holder,
        recipient=recipient,
        model_recipients=(other_route,),
    )
    legacy = _grant(
        grant_id="legacy-grant",
        holder=holder,
        recipient=recipient,
    )
    _issue(journal, legacy, key)
    _issue(journal, grant_a, key)
    _issue(journal, grant_b, key)

    _hold(journal, scope, ("legacy-grant",), None)
    with pytest.raises(SourceAccessRefusal, match="source_model_recipient_not_admitted"):
        _hold(journal, scope, ("legacy-grant",), route)
    _hold(journal, scope, ("grant-a",), route)
    _hold(journal, scope, ("grant-b",), other_route)
    for wrong_route in (
        SourceModelRecipient(provider="other", model=route.model, url=route.url),
        SourceModelRecipient(provider=route.provider, model="other", url=route.url),
        SourceModelRecipient(provider=route.provider, model=route.model, url=other_route.url),
    ):
        with pytest.raises(SourceAccessRefusal, match="source_model_recipient_not_admitted"):
            _hold(journal, scope, ("grant-a",), wrong_route)
    with pytest.raises(SourceAccessRefusal, match="source_model_recipient_not_admitted"):
        _hold(journal, scope, ("grant-a", "grant-b"), route)
    with pytest.raises(SourceAccessRefusal, match="source_model_grant_required"):
        _hold(journal, scope, (), route)
    with pytest.raises(SourceAccessRefusal, match="source_grant_effect_forbidden"):
        with journal.hold_source_currentness(
            ("grant-a",), scope=scope, required_effects=("read",), model_recipient=route
        ):
            pass


def test_revoking_one_model_grant_keeps_an_independent_recipient_current(tmp_path: Path) -> None:
    holder, recipient, scope, key, route, other_route = _material()
    journal = _journal(tmp_path / "rights.sqlite3", holder, key)
    grant_a = _grant(
        grant_id="model-a-grant",
        holder=holder,
        recipient=recipient,
        model_recipients=(route,),
    )
    grant_b = _grant(
        grant_id="model-b-grant",
        holder=holder,
        recipient=recipient,
        model_recipients=(other_route,),
    )
    event_digest = _issue(journal, grant_a, key)
    _issue(journal, grant_b, key)
    _hold(journal, scope, ("model-a-grant",), route)
    _hold(journal, scope, ("model-b-grant",), other_route)

    now = datetime.now(UTC)
    revocation = SourceUseRevocation(
        grant_id="model-a-grant",
        grant_event_sha256=event_digest,
        holder=holder,
        rights_revision=2,
        reason="model-recipient-withdrawn",
        issued_at=now,
    )
    journal.revoke(
        SignedSourceUseRevocation(
            revocation=revocation,
            signature=key.sign(revocation.signature_payload()).hex(),
        )
    )

    with pytest.raises(SourceAccessRefusal, match="source_grant_revoked"):
        _hold(journal, scope, ("model-a-grant",), route)
    _hold(journal, scope, ("model-b-grant",), other_route)
    assert journal.current_head("model-a-grant").status == "revoked"
    assert journal.current_head("model-b-grant").status == "current"


def test_organization_selection_can_narrow_but_never_supply_holder_consent(tmp_path: Path) -> None:
    holder, recipient, scope, key, route, other = _material()
    original = _grant(grant_id="a", holder=holder, recipient=recipient, model_recipients=(route,))
    path = tmp_path / "rights.sqlite3"
    journal = _journal(path, holder, key)
    _issue(journal, original, key)
    peer = original.model_copy(update={"grant_id": "b", "source_id": "source-b"})
    _issue(journal, peer, key)
    _hold(journal, scope, ("a", "b"), route)
    with (
        pytest.raises(RuntimeError, match="incomplete package"),
        journal.installing_sources({(_TENANT, _CELL): frozenset()}),
    ):
        raise RuntimeError("incomplete package")
    reopened_before_install = _journal(path, holder, key)
    assert reopened_before_install.store_identity == journal.store_identity
    _hold(reopened_before_install, scope, ("a", "b"), route)
    with reopened_before_install.installing_sources({(_TENANT, _CELL): frozenset({"source-b"})}):
        pass
    reopened_after_install = _journal(path.parent / "." / path.name, holder, key)
    assert reopened_after_install.store_identity == journal.store_identity
    assert reopened_after_install.current_head("a").status == "current"
    _hold(journal, scope, ("b",), route)
    with pytest.raises(SourceAccessRefusal, match="organization_profile_excludes_source"):
        _hold(journal, scope, ("a",), route)
    _hold(reopened_after_install, scope, ("b",), route)
    with pytest.raises(SourceAccessRefusal, match="organization_profile_excludes_source"):
        _hold(reopened_after_install, scope, ("a",), route)
    with pytest.raises(SourceAccessRefusal, match="source_model_recipient_not_admitted"):
        _hold(reopened_after_install, scope, ("b",), other)
    with reopened_after_install.installing_sources({(_TENANT, _CELL): frozenset({"source-b"})}):
        pass
    with (
        pytest.raises(SourceAccessRefusal, match="organization_profile_conflict"),
        reopened_after_install.installing_sources(
            {(_TENANT, _CELL): frozenset({"source-a", "source-b"})}
        ),
    ):
        pytest.fail("a conflicting startup must stop before committing its new directory")
    with pytest.raises(SourceAccessRefusal, match="organization_profile_excludes_source"):
        _hold(_journal(path, holder, key), scope, ("a",), route)
    _hold(_journal(path, holder, key), scope, ("b",), route)


def test_concurrent_startups_cannot_assign_two_source_profiles_to_one_journal(
    tmp_path: Path,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    holder, recipient, scope, key, route, _other = _material()
    path = tmp_path / "shared-journal.sqlite3"
    journal_a = _journal(path, holder, key)
    journal_b = _journal(path.parent / "." / path.name, holder, key)
    assert journal_a is not journal_b
    assert journal_a.store_identity == journal_b.store_identity
    issued = _grant(grant_id="a", holder=holder, recipient=recipient, model_recipients=(route,))
    _issue(journal_a, issued, key)
    _issue(journal_a, issued.model_copy(update={"grant_id": "b", "source_id": "source-b"}), key)
    gate = Barrier(2)
    committed: list[str] = []
    installers = {"a": journal_a, "b": journal_b}

    def install(label: str) -> str:
        gate.wait(timeout=5)
        try:
            with installers[label].installing_sources(
                {(_TENANT, _CELL): frozenset({"source-" + label})}
            ):
                committed.append(label)
        except SourceAccessRefusal as exc:
            return exc.reason
        return "installed"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(install, ("a", "b"))) == [
            "installed",
            "source_organization_profile_conflict",
        ]
    (winner,) = committed
    reopened = _journal(path, holder, key)
    assert reopened.store_identity == journal_a.store_identity
    with reopened.installing_sources({(_TENANT, _CELL): frozenset({"source-" + winner})}):
        pass
    _hold(reopened, scope, (winner,), route)
    loser = "a" if winner == "b" else "b"
    with pytest.raises(SourceAccessRefusal, match="organization_profile_excludes_source"):
        _hold(reopened, scope, (loser,), route)


def test_model_dispatch_audit_uses_verified_heads_and_records_one_terminal_outcome(
    tmp_path: Path,
) -> None:
    holder, recipient, scope, key, route, other_route = _material()
    path = tmp_path / "model-rights.sqlite3"
    journal = _journal(path, holder, key)
    grant = _grant(
        grant_id="audited-model-grant",
        holder=holder,
        recipient=recipient,
        model_recipients=(route,),
    )
    grant_event = _issue(journal, grant, key)
    request = SourceUseRequest(
        grant_id=grant.grant_id,
        source_id=grant.source_id,
        source_sha256=grant.source_sha256,
        purpose=grant.purpose,
        audience=grant.audience,
        window=grant.window,
    )

    with journal.admit(scope, request, ("read",)):
        pass
    audit_path = path.with_suffix(".access.jsonl")
    source_event = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[0])
    source_metadata = source_event["metadata"]
    assert source_event["decision"] == "admitted"
    assert source_metadata["cell_id"] == _CELL
    assert source_metadata["purpose"] == grant.purpose
    assert source_metadata["audience"] == grant.audience
    assert source_metadata["issuer"] == holder.issuer_id
    assert source_metadata["verifier"] == "source_holder_ed25519_key"
    assert source_metadata["rights_revision"] == grant.rights_revision
    assert source_metadata["grant_event_sha256"] == grant_event
    assert source_metadata["current_event_sha256"] == grant_event

    def hold_model_route(
        recipient_route: SourceModelRecipient,
        *,
        record_admission: bool = True,
    ) -> None:
        with journal.hold_model_dispatch_currentness(
            (grant.grant_id,),
            scope=scope,
            purpose=grant.purpose,
            audience=grant.audience,
            model_recipient=recipient_route,
            record_admission=record_admission,
        ):
            pass

    hold_model_route(route, record_admission=False)
    assert (
        len(
            [
                json.loads(line)
                for line in audit_path.read_text(encoding="utf-8").splitlines()
                if json.loads(line)["table"] == "source_model_dispatch"
            ]
        )
        == 0
    )

    hold_model_route(route)
    with pytest.raises(SourceAccessRefusal, match="source_model_recipient_not_admitted"):
        hold_model_route(other_route)

    reporters: list[Callable[[str], None]] = []
    with journal.hold_model_dispatch_currentness(
        (grant.grant_id,),
        scope=scope,
        purpose=grant.purpose,
        audience=grant.audience,
        model_recipient=route,
        record_admission=False,
    ) as report_refusal:
        reporters.append(report_refusal)
    reporters[0]("model_context_alternate_route_not_admitted")

    events = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["table"] == "source_model_dispatch"
    ]
    assert [event["decision"] for event in events] == ["admitted", "denied", "denied"]
    assert [event["denied_reason"] for event in events] == [
        "",
        "source_model_recipient_not_admitted",
        "model_context_alternate_route_not_admitted",
    ]
    expected_route_digest = (
        "sha256:" + sha256(to_canonical_bytes(route.model_dump(mode="json"))).hexdigest()
    )
    expected_other_digest = (
        "sha256:" + sha256(to_canonical_bytes(other_route.model_dump(mode="json"))).hexdigest()
    )
    assert events[0]["metadata"]["model_recipient_sha256"] == expected_route_digest
    assert events[1]["metadata"]["model_recipient_sha256"] == expected_other_digest
    assert events[2]["metadata"]["model_recipient_sha256"] == expected_route_digest
    for event in events:
        metadata = event["metadata"]
        assert metadata["cell_id"] == _CELL
        assert metadata["purpose"] == grant.purpose
        assert metadata["audience"] == grant.audience
        assert metadata["grants"] == [
            {
                "grant_id": grant.grant_id,
                "source_sha256": grant.source_sha256,
                "issuer": holder.issuer_id,
                "verifier": "source_holder_ed25519_key",
                "rights_revision": grant.rights_revision,
                "grant_event_sha256": grant_event,
                "current_event_sha256": grant_event,
            }
        ]
    with (
        pytest.raises(SourceAccessRefusal, match="source_model_recipient_not_admitted"),
        journal.hold_model_dispatch_currentness(
            (grant.grant_id,),
            scope=scope,
            purpose=grant.purpose,
            audience=grant.audience,
            model_recipient=None,
        ),
    ):
        pytest.fail("A missing recipient must never reach dispatch")
    unresolved = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert unresolved["decision"] == "denied"
    assert unresolved["metadata"]["model_recipient_sha256"] is None

    unknown_request = request.model_copy(
        update={"grant_id": "unknown-grant", "source_id": "unknown-canary"}
    )
    with (
        pytest.raises(SourceAccessRefusal, match="source_grant_unknown"),
        journal.admit(scope, unknown_request, ("read",)),
    ):
        pytest.fail("An unknown grant must not admit a source")
    unknown = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert unknown["decision"] == "denied" and unknown["table"] == "unverified_source"
    assert unknown["metadata"]["source_sha256"] is None
    assert unknown["metadata"]["requested_source_sha256"] == request.source_sha256
    assert unknown["metadata"]["issuer"] is None
    assert "unknown-canary" not in json.dumps(unknown)
    serialized = audit_path.read_text(encoding="utf-8")
    for private_route_value in (
        route.provider,
        route.model,
        route.url,
        other_route.provider,
        other_route.model,
        other_route.url,
        key.sign(grant.signature_payload()).hex(),
    ):
        assert private_route_value not in serialized
