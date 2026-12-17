"""Verify signed source grants bind exact external model recipients."""

from __future__ import annotations

import json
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
