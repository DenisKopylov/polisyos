"""Appoint an ephemeral N9 principal for an isolated protected-writer test."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from polisyos.core import artifacts
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.runtime.quality.open_world_risk import PromotionRuntime
from polisyos.runtime.quality.promotion_permit import (
    SANDBOX_PROMOTION_SELECTION_KIND,
    N9PromotionAppointment,
    ProtectedPromotionHead,
    RuntimeProtectedPromotion,
    SandboxPromotionSelection,
)
from polisyos.runtime.quality.promotion_sequence import CanonicalN9PromotionPort

if TYPE_CHECKING:
    from polisyos.core.contracts.protected_promotion import ProtectedPromotionScope
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore


@dataclass(frozen=True)
class AppointedSandboxN9:
    """Actual issuer and writer with one designated test source."""

    issuer: CanonicalN9PromotionPort
    port: RuntimeProtectedPromotion
    head: ProtectedPromotionHead


def appoint_sandbox_n9(
    *,
    store: ControlPlaneStore,
    artifact_store: artifacts.ArtifactStore,
    scope: ProtectedPromotionScope,
    candidate_ref: SelectedArtifactRef,
    requester_identity: str,
    expected_generation: int | None = None,
) -> AppointedSandboxN9:
    """Install the authorized test grant through the actual scope selection owner."""
    source = SandboxPromotionSelection(scope=scope, candidate_ref=candidate_ref)
    stored = artifact_store.put_json(
        source.model_dump(mode="json"),
        artifacts.ArtifactWriteOptions(
            kind=SANDBOX_PROMOTION_SELECTION_KIND, media_type="application/json"
        ),
        return_selected_profile=True,
    )
    source_ref = SelectedArtifactRef.model_validate(stored.model_dump())
    key = artifacts.KeyPair.generate()
    now = datetime.now(UTC)
    appointment = N9PromotionAppointment(
        scope=scope,
        requester_identity=requester_identity,
        issuer_identity="spiffe://polisyos.test/n9",
        issuer_public_key_pem=key.public_pem().decode(),
        valid_from=now - timedelta(seconds=30),
        expires_at=now + timedelta(minutes=15),
    )
    head = store.install_protected_promotion_selection(
        appointment=appointment,
        selected_source_ref=source_ref,
        candidate_ref=candidate_ref,
        expected_generation=expected_generation,
    )
    issuer = CanonicalN9PromotionPort(
        promotion_runtime=PromotionRuntime(store=artifact_store),
        protected_promotion_signer=artifacts.Ed25519Signer(key.private_key),
    )
    return AppointedSandboxN9(
        issuer=issuer, port=RuntimeProtectedPromotion(store=store, n9=issuer), head=head
    )
