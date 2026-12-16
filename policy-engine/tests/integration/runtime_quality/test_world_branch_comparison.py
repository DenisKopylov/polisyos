"""Exercise regional review, re-read, conflict and rollback at native entrypoints."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from threading import Barrier
from typing import TYPE_CHECKING, Any, Literal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from polisyos.core import artifacts
from polisyos.fabric.world import (
    WorldSnapshotFactWrite,
    WorldSnapshotNodeWrite,
    WorldSnapshotWriteRequest,
    write_world_snapshot,
)
from polisyos.fabric.world.store import (
    WorldBranchHeadConflictError,
    WorldBranchRecord,
    create_world_branch,
    get_world_branch,
    update_world_branch_head,
)
from polisyos.runtime.quality.world_branch_comparison import (
    RegionalBranchApproval,
    RegionalBranchError,
    RegionalBranchTrust,
    RegionalCalibration,
    RegionalMeasurement,
    RegionalMechanism,
    RegionalTariff,
    RegionalTransferSelection,
    SignedRegionalBranchApproval,
    activate_regional_world_branch,
    compare_regional_world_branches,
    pin_regional_snapshot,
    read_regional_world_comparison,
    sign_regional_branch_approval,
    sign_regional_transfer,
)
from tools.ops_runners.runtime.world_branch_comparison import main as world_branch_command

if TYPE_CHECKING:
    from pydantic import BaseModel


_QUESTION = "service-budget"
_NOW = datetime.now(UTC)
_VALID_AT = _NOW - timedelta(days=1)
_ENGINE = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class _Workspace:
    directory: Path
    store: artifacts.FileSystemCAS
    trust: RegionalBranchTrust
    signer: artifacts.Ed25519Signer

    @property
    def world(self) -> Path:
        return self.directory / "world"

    def owner(self) -> RegionalBranchTrust:
        return self.trust

    def persist(
        self,
        name: str,
        branch: str,
        region: str,
        quantity: str,
        calibration: str,
        price: str,
        *,
        parent: str | None = None,
        variable: str = "eligible-households",
        unit: str = "household",
        currency: str = "EUR",
        absent_at_valid_time: bool = False,
        changed_fields: tuple[str, ...] = ("mechanism", "measurement", "calibration", "tariff"),
    ) -> None:
        start = _VALID_AT - timedelta(days=3)
        end = _VALID_AT + timedelta(days=3)
        if absent_at_valid_time:
            start, end = end, end + timedelta(days=3)
        common = {
            "region": region,
            "variable": variable,
            "unit": unit,
            "revision": name,
            "valid_from": start,
            "valid_until": end,
        }
        facts: dict[str, BaseModel] = {
            "mechanism": RegionalMechanism(
                mechanism="service-coverage",
                revision="service-coverage-v1",
                variable="eligible-households",
                unit="household",
                assumptions="fixed-service-per-unit",
                structural_hypothesis="linear-cost-structure",
                units_per_observation=Decimal("1"),
            ),
            "measurement": RegionalMeasurement(**common, quantity=Decimal(quantity)),
            "calibration": RegionalCalibration(**common, multiplier=Decimal(calibration)),
            "tariff": RegionalTariff(**common, unit_price=Decimal(price), currency=currency),
        }
        tx_time = (_NOW - timedelta(seconds=10)).isoformat()
        request = WorldSnapshotWriteRequest(
            snapshot_root=self.world,
            snapshot_id=name,
            branch_name=branch,
            as_of_valid_time=_VALID_AT.isoformat(),
            as_of_tx_time=tx_time,
            provenance={"owner": region},
            nodes=(
                WorldSnapshotNodeWrite(
                    node_id=_QUESTION,
                    kind="cost",
                    label=_QUESTION,
                    artifact_id=None,
                    props_ref=None,
                ),
            ),
            facts=tuple(
                WorldSnapshotFactWrite(
                    fact_id=f"{_QUESTION}.{field}",
                    schema_version="1.0",
                    subject_id=_QUESTION,
                    predicate_id=f"regional.{field}",
                    object_value=value.model_dump_json(),
                    target_id=None,
                    valid_time=start.isoformat(),
                    tx_time=tx_time,
                    provenance_json={"held_revision": name, "issuer": region},
                    trust_json=None,
                    legal_json=None,
                    segment_id="regional-native",
                )
                for field, value in facts.items()
                if field in changed_fields
            ),
        )
        write_world_snapshot(
            self.directory / f"{name}-building.duckdb",
            request,
            stage_from_snapshot_id=parent,
        )

    def branch(self, name: str, parent: str, *, protected: bool = False) -> None:
        create_world_branch(
            self.world, branch_name=name, base_snapshot_id=parent, verified_head_required=protected
        )

    def start_region(self, region: str, quantity: str, calibration: str, price: str) -> str:
        initial = f"{region}-initial"
        seed = f"{region}-seed"
        self.branch(seed, "ancestor")
        self.persist(initial, seed, region, quantity, calibration, price, parent="ancestor")
        self.branch(region, initial, protected=True)
        return initial

    def select(
        self,
        region: str,
        proposed: str,
        *,
        operation: Literal["advance", "rollback"] = "advance",
        maximum_cost: Decimal = Decimal("400"),
    ) -> RegionalTransferSelection:
        head = get_world_branch(self.world, region)
        return RegionalTransferSelection(
            workspace=self.trust.workspace,
            appointment_revision=self.trust.appointment_revision,
            branch=region,
            expected_revision=head.head_revision,
            operation=operation,
            ancestor=pin_regional_snapshot(self.world, "ancestor"),
            source=pin_regional_snapshot(self.world, "source"),
            current=pin_regional_snapshot(self.world, head.head_snapshot_id),
            proposed=pin_regional_snapshot(self.world, proposed),
            question=_QUESTION,
            mechanism="service-coverage",
            source_region="north",
            target_region=region,
            variable="eligible-households",
            unit="household",
            currency="EUR",
            maximum_projected_cost=maximum_cost,
            valid_at=_VALID_AT,
            issued_at=datetime.now(UTC),
            expires_at=_NOW + timedelta(hours=1),
        )

    def compare(self, selection: RegionalTransferSelection) -> artifacts.ArtifactRef:
        return compare_regional_world_branches(
            self.world,
            self.store,
            self.trust,
            sign_regional_transfer(selection, self.signer, owner=self.trust.owner),
            now=datetime.now(UTC),
        )

    def approval(self, comparison: artifacts.ArtifactRef) -> SignedRegionalBranchApproval:
        return sign_regional_branch_approval(
            RegionalBranchApproval(
                workspace=self.trust.workspace,
                appointment_revision=self.trust.appointment_revision,
                comparison=comparison,
                issued_at=datetime.now(UTC),
                expires_at=_NOW + timedelta(minutes=30),
            ),
            self.signer,
            owner=self.trust.owner,
        )

    def activate(self, ref: artifacts.ArtifactRef) -> WorldBranchRecord:
        return activate_regional_world_branch(
            self.world, self.store, self.owner, self.approval(ref)
        )

    def save(self, name: str, value: BaseModel) -> Path:
        path = self.directory / f"{name}.json"
        path.write_text(value.model_dump_json(), encoding="utf-8")
        return path

    def cli(self, *args: str, fresh: bool = False) -> dict[str, Any]:
        command = ["--workspace", str(self.directory), *args]
        if not fresh:
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                status = world_branch_command(command)
            assert status == 0, stderr.getvalue()
            return json.loads(stdout.getvalue())
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "tools.cli",
                "runtime",
                "world-branch-comparison",
                *command,
            ],
            cwd=_ENGINE,
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": f"{_ENGINE / 'src'}:{_ENGINE}",
            },
            capture_output=True,
            check=False,
            text=True,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        return json.loads(result.stdout)


@pytest.fixture
def regional_workspace(tmp_path: Path) -> _Workspace:
    key = Ed25519PrivateKey.generate()
    trust = RegionalBranchTrust(
        workspace="native-regional-fixture",
        appointment_revision="local-owner-1",
        owner="local-regional-owner",
        owner_public_key=key.public_key()
        .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        .decode(),
        branches=("west", "coast"),
    )
    workspace = _Workspace(
        tmp_path, artifacts.FileSystemCAS(tmp_path / "cas"), trust, artifacts.Ed25519Signer(key)
    )
    workspace.save("regional-owner", trust)
    workspace.persist("ancestor", "north-base", "north", "95", "1.2", "2")
    workspace.branch("north", "ancestor")
    workspace.persist("source", "north", "north", "100", "1.2", "2", parent="ancestor")
    update_world_branch_head(
        workspace.world,
        branch_name="north",
        head_snapshot_id="source",
        actor=trust.owner,
        reason="native fixture source release",
    )
    return workspace


def test_regional_cli_reopens_competing_versions_and_rollback(
    regional_workspace: _Workspace,
) -> None:
    ws = regional_workspace
    base = ws.start_region("west", "80", "1.25", "3")
    ws.persist("west-advance", "west", "west", "90", "1.1", "3", parent=base)
    ws.persist("west-race", "west", "west", "100", "1.2", "3", parent=base)
    selection = ws.select("west", "west-advance")
    signed = sign_regional_transfer(selection, ws.signer, owner=ws.trust.owner)
    signed_path = ws.save("scope-west", signed)
    ref = artifacts.ArtifactRef.model_validate(ws.cli("compare", str(signed_path)))
    ref_path = ws.save("comparison-west", ref)
    result = ws.cli("read", str(ref_path))
    assert result["costs"] == {
        "source_cost": "240.0",
        "current_cost": "300.00",
        "proposed_cost": "297.0",
        "proposed_change": "-3.00",
    }
    assert result["findings"] == [] and result["authority_level"] == "local_branch_only"
    assert ws.cli("history", "west")["selected"]["snapshot_id"] == base
    other = ws.compare(ws.select("west", "west-race"))
    barrier = Barrier(2)

    def attempt(compared: artifacts.ArtifactRef) -> tuple[str, str]:
        barrier.wait(timeout=30)
        try:
            return ("activated", ws.activate(compared).head_snapshot_id)
        except WorldBranchHeadConflictError as exc:
            return ("refused", exc.code)

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = dict(executor.map(attempt, (ref, other)))
    assert outcomes["refused"] == "world_branch_expected_head_changed"
    assert outcomes["activated"] in {"west-advance", "west-race"}
    winner = outcomes["activated"]
    active = ws.cli("history", "west")
    assert active["selected"]["snapshot_id"] == winner
    events = active["governance"]["governance_events"]
    active_event = next(event for event in events if event["event_kind"] == "branch_head_updated")
    assert active_event["retained_audit_ref"].startswith("sha256:")

    rollback = ws.compare(ws.select("west", base, operation="rollback"))
    rollback_ref = ws.save("comparison-west-rollback", rollback)
    result = ws.cli("activate", str(ws.save("rollback-owner", ws.approval(rollback))))
    assert result["head_snapshot_id"] == base and result["head_revision"] == 3
    assert result["governance_events"][-1]["event_kind"] == "branch_head_rolled_back"
    assert ws.cli("history", "west")["selected"]["snapshot_id"] == base
    assert (
        ws.cli("history", "west", "--as-of-tx-time", active_event["created_at"])["selected"][
            "snapshot_id"
        ]
        == winner
    )
    rebuilt = ws.cli("read", str(rollback_ref), fresh=True)
    assert Decimal(rebuilt["costs"]["proposed_cost"]) == Decimal("300")
    assert Decimal(rebuilt["costs"]["current_cost"]) == (
        Decimal("297") if winner == "west-advance" else Decimal("360")
    )
    assert ws.cli("read", str(ref_path))["costs"]["proposed_cost"] == "297.0"


def test_new_region_distinguishes_data_calibration_and_wrong_scope(
    regional_workspace: _Workspace,
) -> None:
    ws = regional_workspace
    base = ws.start_region("coast", "75", "1.1", "2.5")
    ws.persist(
        "coast-data",
        "coast",
        "coast",
        "110",
        "1.1",
        "2.5",
        parent=base,
        changed_fields=("measurement",),
    )
    data_ref = ws.compare(ws.select("coast", "coast-data"))
    ws.save("comparison-coast-data", data_ref)
    data = read_regional_world_comparison(ws.world, ws.store, ws.trust, data_ref)
    assert data.costs and data.costs.proposed_cost == Decimal("302.5")
    assert data.changed_inputs == ("measurement",)
    assert ws.activate(data_ref).head_snapshot_id == "coast-data"
    ws.persist(
        "coast-valid",
        "coast",
        "coast",
        "110",
        "1.2",
        "2.5",
        parent="coast-data",
        changed_fields=("calibration",),
    )
    ws.persist(
        "coast-variable",
        "coast",
        "coast",
        "110",
        "1.2",
        "2.5",
        parent="coast-data",
        variable="served",
    )
    ws.persist(
        "coast-period",
        "coast",
        "coast",
        "110",
        "1.2",
        "2.5",
        parent="coast-data",
        absent_at_valid_time=True,
    )
    ws.persist(
        "coast-territory",
        "coast",
        "other",
        "110",
        "1.2",
        "2.5",
        parent="coast-data",
        unit="person",
        currency="USD",
    )
    selected = ws.select("coast", "coast-valid")
    accepted = ws.compare(selected)
    ws.save("comparison-coast-calibration", accepted)
    result = read_regional_world_comparison(ws.world, ws.store, ws.trust, accepted)
    assert result.costs and result.costs.proposed_cost == Decimal("330")
    assert result.changed_inputs == ("calibration",)
    assert result.proposed.mechanism == result.current.mechanism

    for proposed, reasons in [
        ("coast-variable", ("variable_outside_scope",)),
        ("coast-period", ("period_outside_scope",)),
        (
            "coast-territory",
            ("currency_incompatible", "territory_outside_scope", "unit_incompatible"),
        ),
    ]:
        comparison = ws.compare(ws.select("coast", proposed))
        blocked = read_regional_world_comparison(ws.world, ws.store, ws.trust, comparison)
        assert blocked.costs is None and blocked.findings == reasons
        with pytest.raises(WorldBranchHeadConflictError, match="world_branch_successor_unverified"):
            ws.activate(comparison)

    cost = ws.compare(ws.select("coast", "coast-valid", maximum_cost=Decimal("300")))
    assert read_regional_world_comparison(ws.world, ws.store, ws.trust, cost).findings == (
        "cost_above_owner_limit",
    )
    counterfeit = sign_regional_transfer(
        selected, artifacts.Ed25519Signer(Ed25519PrivateKey.generate()), owner=ws.trust.owner
    )
    with pytest.raises(RegionalBranchError, match="regional_owner_signature_invalid"):
        compare_regional_world_branches(
            ws.world, ws.store, ws.trust, counterfeit, now=datetime.now(UTC)
        )
    dishonest = ws.approval(accepted)
    dishonest = dishonest.model_copy(
        update={"approval": dishonest.approval.model_copy(update={"comparison": cost})}
    )
    with pytest.raises(RegionalBranchError, match="regional_owner_signature_invalid"):
        activate_regional_world_branch(ws.world, ws.store, ws.owner, dishonest)
    assert ws.activate(accepted).head_snapshot_id == "coast-valid"
    with pytest.raises(WorldBranchHeadConflictError, match="world_branch_expected_head_changed"):
        ws.activate(accepted)


def test_missing_snapshot_backend_blocks_pinning_before_read(tmp_path: Path) -> None:
    """Keep the review module importable without the optional world backend."""
    script = """
import sys
from pathlib import Path

sys.modules["duckdb"] = None
from polisyos.runtime.quality.world_branch_comparison import RegionalBranchError, pin_regional_snapshot

try:
    pin_regional_snapshot(Path(sys.argv[1]), "source")
except RegionalBranchError as exc:
    assert str(exc) == "regional_snapshot_backend_unavailable"
else:
    raise AssertionError("snapshot admitted without its backend")
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert not list(tmp_path.iterdir())
