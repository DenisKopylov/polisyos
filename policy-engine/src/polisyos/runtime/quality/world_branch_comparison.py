"""Runtime review of regional transfers and exact Fabric head decisions."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from hashlib import file_digest
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

import polisyos.fabric as fabric
import polisyos.fabric.world as world
from polisyos.core import artifacts, canon
from polisyos.fabric.data_plane import parse_datetime_utc

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.fabric.world import WorldBranchRecord, WorldSnapshotRecord

_SCOPE_DOMAIN = b"polisyos.runtime.regional_transfer.scope.v1"
_APPROVAL_DOMAIN = b"polisyos.runtime.regional_transfer.approval.v1"
_COMPARISON_KIND = "runtime.regional_world_comparison"
_COMPARISON_SCHEMA = "polisyos.runtime.regional_world_comparison.v1"
_APPROVAL_KIND = "runtime.regional_world_branch_approval"
_PRODUCER = artifacts.ProducerInfo(
    component="polisyos.runtime.quality.world_branch_comparison", version="1"
)
_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
_ID = Annotated[str, Field(pattern=_ID_PATTERN)]
_DIGEST = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
_CURRENCY = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
_NONNEGATIVE = Annotated[Decimal, Field(ge=0, max_digits=24, decimal_places=8)]
_POSITIVE = Annotated[Decimal, Field(gt=0, max_digits=24, decimal_places=8)]


class RegionalBranchError(ValueError):
    """The selected local branch or its retained evidence cannot be admitted."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class SnapshotPin(_Model):
    """Exact Fabric bytes and their selected lineage and temporal coordinates."""

    snapshot_id: _ID
    content_hash: _DIGEST
    metadata_hash: _DIGEST


class RegionalBranchTrust(_Model):
    """A local workspace's configured appointment for regional review."""

    workspace: _ID
    appointment_revision: _ID
    owner: _ID
    owner_public_key: str = Field(min_length=1, max_length=4096)
    branches: tuple[_ID, ...] = Field(min_length=1)
    authority_level: Literal["local_branch_only"] = "local_branch_only"

    def verify(
        self, claims: BaseModel, signature: artifacts.DetachedSignature, domain: bytes
    ) -> None:
        """Validate content and signer against the configured owner key."""
        verifier = artifacts.Ed25519Verifier(strict_identity=True)
        key = verifier.load_trusted_key_pem(self.owner_public_key.encode(), identity=self.owner)
        content = canon.to_canonical_bytes(claims.model_dump(mode="json"))
        artifact_id = artifacts.ArtifactID(canon.content_hash(content, prefix=True))
        if (
            signature.signer_identity != self.owner
            or signature.key_id != key
            or not verifier.verify(artifact_id, content, domain, signature).ok
        ):
            raise RegionalBranchError("regional_owner_signature_invalid")


class RegionalTransferSelection(_Model):
    """Owner-issued question, comparison coordinates and institutional limits."""

    workspace: _ID
    appointment_revision: _ID
    branch: _ID
    expected_revision: int = Field(ge=1)
    operation: Literal["advance", "rollback"]
    ancestor: SnapshotPin
    source: SnapshotPin
    current: SnapshotPin
    proposed: SnapshotPin
    question: _ID
    mechanism: _ID
    source_region: _ID
    target_region: _ID
    variable: _ID
    unit: _ID
    currency: _CURRENCY
    maximum_projected_cost: _NONNEGATIVE
    valid_at: AwareDatetime
    issued_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def _bounded_selection(self) -> Self:
        if self.issued_at >= self.expires_at or self.source_region == self.target_region:
            raise ValueError("regional_selection_scope_invalid")
        if self.current == self.proposed:
            raise ValueError("regional_selection_successor_unchanged")
        return self


class SignedRegionalTransfer(_Model):
    """Local decision owner's authenticated comparison selection."""

    selection: RegionalTransferSelection
    signature: artifacts.DetachedSignature


class RegionalBranchApproval(_Model):
    """One local owner's decision over an already readable comparison."""

    workspace: _ID
    appointment_revision: _ID
    comparison: artifacts.ArtifactRef
    issued_at: AwareDatetime
    expires_at: AwareDatetime


class SignedRegionalBranchApproval(_Model):
    """Detached decision over the exact comparison view and owner appointment."""

    approval: RegionalBranchApproval
    signature: artifacts.DetachedSignature


class RegionalMechanism(_Model):
    """Identity and per-unit cost rule shared by the selected regions."""

    mechanism: _ID
    revision: _ID
    variable: _ID
    unit: _ID
    assumptions: _ID
    structural_hypothesis: _ID
    units_per_observation: _POSITIVE


class _RegionalDatum(_Model):
    region: _ID
    variable: _ID
    unit: _ID
    revision: _ID
    valid_from: AwareDatetime
    valid_until: AwareDatetime

    @model_validator(mode="after")
    def _nonempty_period(self) -> Self:
        if self.valid_from >= self.valid_until:
            raise ValueError("regional_input_period_invalid")
        return self


class RegionalMeasurement(_RegionalDatum):
    """Observation from the applicable regional source revision."""

    quantity: _NONNEGATIVE


class RegionalCalibration(_RegionalDatum):
    """Calibration reported separately from the measured facts."""

    multiplier: _POSITIVE


class RegionalTariff(_RegionalDatum):
    """Local quote in a named currency per observation unit."""

    currency: _CURRENCY
    unit_price: _NONNEGATIVE


class RegionalInputs(_Model):
    """Exactly one selected mechanism, fact, calibration and quote."""

    mechanism: RegionalMechanism
    measurement: RegionalMeasurement
    calibration: RegionalCalibration
    tariff: RegionalTariff

    def cost(self) -> Decimal:
        """Evaluate the selected unit cost on the observed volume."""
        with localcontext() as context:
            context.prec = 132
            return (
                self.mechanism.units_per_observation
                * self.measurement.quantity
                * self.calibration.multiplier
                * self.tariff.unit_price
            )


class RegionalCostComparison(_Model):
    """Computed costs under a single applicable question and currency."""

    source_cost: Decimal
    current_cost: Decimal
    proposed_cost: Decimal
    proposed_change: Decimal


class RegionalWorldComparison(_Model):
    """Fresh-readable regional result and explicit limits of its authority."""

    schema_version: Literal["polisyos.runtime.regional_world_comparison.v1"] = _COMPARISON_SCHEMA
    signed_scope: SignedRegionalTransfer
    source: RegionalInputs
    current: RegionalInputs
    proposed: RegionalInputs
    changed_inputs: tuple[str, ...]
    findings: tuple[str, ...]
    costs: RegionalCostComparison | None
    authority_level: Literal["local_branch_only"] = "local_branch_only"


def pin_regional_snapshot(snapshot_root: Path, snapshot_id: str) -> SnapshotPin:
    """Pin one immutable local snapshot and its logical version coordinates."""
    if not re.fullmatch(_ID_PATTERN, snapshot_id):
        raise RegionalBranchError("regional_snapshot_id_invalid")
    try:
        record = fabric.resolve_world_snapshot(snapshot_root, snapshot_id=snapshot_id)
    except ModuleNotFoundError as exc:
        if exc.name != "duckdb":
            raise
        raise RegionalBranchError("regional_snapshot_backend_unavailable") from exc
    expected = snapshot_root.resolve() / "snapshots" / f"{snapshot_id}.duckdb"
    if record.snapshot_id != snapshot_id or Path(record.snapshot_path).resolve() != expected:
        raise RegionalBranchError("regional_snapshot_storage_outside_owner")
    with expected.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    return SnapshotPin(
        snapshot_id=snapshot_id,
        content_hash=f"sha256:{digest}",
        metadata_hash=canon.fingerprint(
            {
                "snapshot_id": snapshot_id,
                "created_at": record.created_at,
                "branch_name": record.branch_name,
                "base_snapshot_id": record.base_snapshot_id,
                "as_of_tx_time": record.as_of_tx_time,
                "as_of_valid_time": record.as_of_valid_time,
            },
            prefix=True,
        ),
    )


def _require_pinned_snapshot(snapshot_root: Path, pin: SnapshotPin) -> WorldSnapshotRecord:
    if pin_regional_snapshot(snapshot_root, pin.snapshot_id) != pin:
        raise RegionalBranchError("regional_snapshot_bytes_changed")
    return fabric.resolve_world_snapshot(snapshot_root, snapshot_id=pin.snapshot_id)


def _lineage_contains(snapshot_root: Path, child: WorldSnapshotRecord, ancestor: str) -> bool:
    seen: set[str] = set()
    while child.snapshot_id not in seen:
        if child.snapshot_id == ancestor:
            return True
        if child.base_snapshot_id is None:
            return False
        if not re.fullmatch(_ID_PATTERN, child.base_snapshot_id):
            raise RegionalBranchError("regional_ancestor_id_invalid")
        seen.add(child.snapshot_id)
        child = fabric.resolve_world_snapshot(snapshot_root, snapshot_id=child.base_snapshot_id)
    return False


def _read_inputs(snapshot_root: Path, pin: SnapshotPin, question: str) -> RegionalInputs:
    predicates = {
        "regional.mechanism": RegionalMechanism,
        "regional.measurement": RegionalMeasurement,
        "regional.calibration": RegionalCalibration,
        "regional.tariff": RegionalTariff,
    }
    snapshot = _require_pinned_snapshot(snapshot_root, pin)
    if snapshot.as_of_tx_time is None:
        raise RegionalBranchError("regional_snapshot_transaction_time_unestablished")
    known_at = parse_datetime_utc(snapshot.as_of_tx_time)
    with fabric.SimulationDB(db_path=":memory:") as db:
        rows = fabric.execute_world_query(
            db,
            fabric.WorldQueryRequest(
                table="world_facts",
                columns=("predicate_id", "object_value", "tx_time", "valid_time"),
                where={"subject_id": question},
                order_by=("fact_id",),
                limit=64,
                snapshot_root=snapshot_root,
                snapshot_id=pin.snapshot_id,
            ),
        )
    if len(rows) == 64:
        raise RegionalBranchError("regional_fact_denominator_unestablished")
    parsed: dict[str, _Model] = {}
    for predicate, value, tx_time, valid_time in rows.itertuples(index=False, name=None):
        model = predicates.get(predicate)
        if model is None:
            continue
        name = predicate.split(".", 1)[-1]
        if name in parsed or not isinstance(value, str):
            raise RegionalBranchError("regional_fact_selection_ambiguous")
        fact = model.model_validate_json(value)
        if parse_datetime_utc(tx_time) > known_at or (
            isinstance(fact, _RegionalDatum) and parse_datetime_utc(valid_time) != fact.valid_from
        ):
            raise RegionalBranchError("regional_fact_time_disagrees")
        parsed[name] = fact
    _require_pinned_snapshot(snapshot_root, pin)
    return RegionalInputs.model_validate(parsed)


def _scope_issues(
    scope: RegionalTransferSelection, inputs: RegionalInputs, region: str
) -> set[str]:
    issues: set[str] = set()
    mechanism = inputs.mechanism
    if mechanism.mechanism != scope.mechanism:
        issues.add("mechanism_not_appointed")
    if mechanism.variable != scope.variable:
        issues.add("variable_outside_scope")
    if mechanism.unit != scope.unit:
        issues.add("unit_incompatible")
    for datum in (inputs.measurement, inputs.calibration, inputs.tariff):
        if datum.region != region:
            issues.add("territory_outside_scope")
        if datum.variable != scope.variable:
            issues.add("variable_outside_scope")
        if datum.unit != scope.unit:
            issues.add("unit_incompatible")
        if not datum.valid_from <= scope.valid_at < datum.valid_until:
            issues.add("period_outside_scope")
    if inputs.tariff.currency != scope.currency:
        issues.add("currency_incompatible")
    return issues


def _recompute(
    snapshot_root: Path,
    signed_scope: SignedRegionalTransfer,
    trust: RegionalBranchTrust,
) -> RegionalWorldComparison:
    scope = signed_scope.selection
    if (
        scope.workspace != trust.workspace
        or scope.appointment_revision != trust.appointment_revision
        or scope.branch not in trust.branches
    ):
        raise RegionalBranchError("regional_scope_not_appointed")
    trust.verify(scope, signed_scope.signature, _SCOPE_DOMAIN)
    _require_pinned_snapshot(snapshot_root, scope.ancestor)
    branch = fabric.get_world_branch(snapshot_root, scope.branch)
    if not branch.verified_head_required:
        raise RegionalBranchError("regional_branch_requires_protected_head")
    for pin in (scope.source, scope.current, scope.proposed):
        record = _require_pinned_snapshot(snapshot_root, pin)
        if not _lineage_contains(snapshot_root, record, scope.ancestor.snapshot_id):
            raise RegionalBranchError("regional_common_ancestor_unestablished")
        if (
            record.as_of_tx_time is None
            or parse_datetime_utc(record.as_of_tx_time) > scope.issued_at
            or parse_datetime_utc(record.created_at) > scope.issued_at
        ):
            raise RegionalBranchError("regional_snapshot_transaction_time_unestablished")

    source = _read_inputs(snapshot_root, scope.source, scope.question)
    current = _read_inputs(snapshot_root, scope.current, scope.question)
    proposed = _read_inputs(snapshot_root, scope.proposed, scope.question)
    issues = (
        _scope_issues(scope, source, scope.source_region)
        | _scope_issues(scope, current, scope.target_region)
        | _scope_issues(scope, proposed, scope.target_region)
    )
    if not source.mechanism == current.mechanism == proposed.mechanism:
        issues.add("mechanism_requires_reevaluation")
    if not issues and proposed.cost() > scope.maximum_projected_cost:
        issues.add("cost_above_owner_limit")
    costs = None
    if not issues:
        with localcontext() as context:
            context.prec = 132
            costs = RegionalCostComparison(
                source_cost=source.cost(),
                current_cost=current.cost(),
                proposed_cost=proposed.cost(),
                proposed_change=proposed.cost() - current.cost(),
            )
    changed = [
        name
        for name in ("measurement", "calibration", "tariff")
        if getattr(current, name) != getattr(proposed, name)
    ]
    changed.extend(
        f"mechanism.{name}"
        for name in RegionalMechanism.model_fields
        if getattr(current.mechanism, name) != getattr(proposed.mechanism, name)
    )
    return RegionalWorldComparison(
        signed_scope=signed_scope,
        source=source,
        current=current,
        proposed=proposed,
        changed_inputs=tuple(changed),
        findings=tuple(sorted(issues)),
        costs=costs,
    )


def compare_regional_world_branches(
    snapshot_root: Path,
    store: artifacts.FileSystemCAS,
    trust: RegionalBranchTrust,
    signed_scope: SignedRegionalTransfer,
    *,
    now: datetime,
) -> artifacts.ArtifactRef:
    """Read real Fabric rows, calculate both regions and persist an exact comparison."""
    scope = signed_scope.selection
    if not scope.issued_at <= now < scope.expires_at:
        raise RegionalBranchError("regional_scope_not_current")
    comparison = _recompute(snapshot_root, signed_scope, trust)
    return store.put_json(
        comparison.model_dump(mode="json"),
        artifacts.PutOptions(
            kind=_COMPARISON_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name=_COMPARISON_SCHEMA, version="1"),
            producer=_PRODUCER,
        ),
        return_selected_profile=True,
    )


def read_regional_world_comparison(
    snapshot_root: Path,
    store: artifacts.FileSystemCAS,
    trust: RegionalBranchTrust,
    ref: artifacts.ArtifactRef,
) -> RegionalWorldComparison:
    """Reopen the immutable regional result and independently recompute its meaning."""
    if ref.kind != _COMPARISON_KIND or ref.manifest_profile_sha256 is None:
        raise RegionalBranchError("regional_comparison_ref_not_exact")
    raw = artifacts.read_core_json_artifact_bytes(store, ref)
    manifest = store.get_manifest(ref)
    if manifest.producer != _PRODUCER or manifest.artifact_schema != artifacts.SchemaInfo(
        name=_COMPARISON_SCHEMA, version="1"
    ):
        raise RegionalBranchError("regional_comparison_provenance_disagrees")
    stored = RegionalWorldComparison.model_validate_json(raw)
    if stored != _recompute(snapshot_root, stored.signed_scope, trust):
        raise RegionalBranchError("regional_comparison_replay_disagrees")
    return stored


def activate_regional_world_branch(
    snapshot_root: Path,
    store: artifacts.FileSystemCAS,
    trusted_appointment: Callable[[], RegionalBranchTrust],
    signed_approval: SignedRegionalBranchApproval,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> WorldBranchRecord:
    """Validate the selected comparison under the protected Fabric head lock."""
    approval = signed_approval.approval

    def require_approval() -> RegionalBranchTrust:
        trust = trusted_appointment()
        if (
            approval.workspace != trust.workspace
            or approval.appointment_revision != trust.appointment_revision
            or not approval.issued_at <= clock() < approval.expires_at
        ):
            raise RegionalBranchError("regional_approval_not_current")
        trust.verify(approval, signed_approval.signature, _APPROVAL_DOMAIN)
        return trust

    trust = require_approval()
    comparison = read_regional_world_comparison(snapshot_root, store, trust, approval.comparison)
    scope = comparison.signed_scope.selection
    if not scope.issued_at <= approval.issued_at < approval.expires_at <= scope.expires_at:
        raise RegionalBranchError("regional_approval_outside_selection")

    def verify(branch: WorldBranchRecord, successor: WorldSnapshotRecord, actor: str) -> str | None:
        current_trust = require_approval()
        reread = read_regional_world_comparison(
            snapshot_root, store, current_trust, approval.comparison
        )
        accepted = {
            event.target_snapshot_id
            for event in branch.governance_events
            if event.event_kind
            in {"branch_created", "branch_head_updated", "branch_head_rolled_back"}
        }
        if (
            actor != current_trust.owner
            or reread.findings
            or reread.costs is None
            or (successor.snapshot_id in accepted) != (scope.operation == "rollback")
        ):
            return None
        record = store.put_json(
            signed_approval.model_dump(mode="json"),
            artifacts.PutOptions(
                kind=_APPROVAL_KIND,
                media_type="application/json",
                producer=_PRODUCER,
                inputs=[
                    artifacts.input_ref_from_artifact_ref(approval.comparison, role="comparison")
                ],
            ),
            return_selected_profile=True,
        )
        if require_approval() != current_trust:
            raise RegionalBranchError("regional_appointment_changed_during_readback")
        return f"{record.artifact_id}@{record.manifest_profile_sha256}"

    return world.update_world_branch_head(
        snapshot_root,
        branch_name=scope.branch,
        head_snapshot_id=scope.proposed.snapshot_id,
        actor=trust.owner,
        reason=f"regional_transfer_{scope.operation}",
        expected_head_revision=scope.expected_revision,
        expected_head_snapshot_id=scope.current.snapshot_id,
        verify_head=verify,
    )


def sign_regional_transfer(
    selection: RegionalTransferSelection, signer: artifacts.Ed25519Signer, *, owner: str
) -> SignedRegionalTransfer:
    """Produce the selected local owner's detached scope decision."""
    content = canon.to_canonical_bytes(selection.model_dump(mode="json"))
    return SignedRegionalTransfer(
        selection=selection,
        signature=signer.sign(
            artifacts.ArtifactID(canon.content_hash(content, prefix=True)),
            content,
            _SCOPE_DOMAIN,
            signer_identity=owner,
        ),
    )


def sign_regional_branch_approval(
    approval: RegionalBranchApproval, signer: artifacts.Ed25519Signer, *, owner: str
) -> SignedRegionalBranchApproval:
    """Produce the local owner's decision for one exact displayed comparison."""
    content = canon.to_canonical_bytes(approval.model_dump(mode="json"))
    return SignedRegionalBranchApproval(
        approval=approval,
        signature=signer.sign(
            artifacts.ArtifactID(canon.content_hash(content, prefix=True)),
            content,
            _APPROVAL_DOMAIN,
            signer_identity=owner,
        ),
    )
