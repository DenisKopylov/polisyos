"""Prove package applicability, actual removed effects, and scoped evidence loss."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from fractions import Fraction
from itertools import combinations, permutations
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from pydantic import TypeAdapter

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    load_core_json_artifact,
)
from polisyos.runtime.quality.design_axes.executed_composition import (
    read_executed_composition,
)
from polisyos.runtime.quality.policy_package import (
    PolicyPackageRead,
    PolicyPackageRequest,
    PolicyPackageTrust,
    execute_policy_package,
    read_policy_package,
)
from tests._helpers.policy_package import MAJORITY, ORDERS, build_policy_package_case

if TYPE_CHECKING:
    from polisyos.runtime.quality.policy_package import PackageArmReading
    from tests._helpers.policy_package import PackageCase

_NAMES = ("capacity_clash", "capacity_dependency", *ORDERS)


def _fixture(
    root: Path,
) -> tuple[FileSystemCAS, dict[str, PolicyPackageRequest], PolicyPackageTrust]:
    fixture = build_policy_package_case(root)
    _export_fixture(root, fixture)
    return fixture.store, fixture.requests, fixture.trust


def _export_fixture(root: Path, fixture: PackageCase) -> None:
    (root / "trust.json").write_text(fixture.trust.model_dump_json(indent=2))
    for name, request in fixture.requests.items():
        (root / f"{name}-request.json").write_text(request.model_dump_json(indent=2))
    (root / "docket-notices.json").write_bytes(
        TypeAdapter(tuple[ArtifactRef, ...]).dump_json(fixture.legal.docket.notice_refs)
    )


def _cli(root: Path, selector: str, path: Path) -> PolicyPackageRead:
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "review-policy-package",
            "--cas-root",
            str(root / "cas"),
            "--trust",
            str(root / "trust.json"),
            selector,
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=240,
    )
    assert result.returncode == 0, result.stderr
    return PolicyPackageRead.model_validate_json(result.stdout)


def _arms(result: PolicyPackageRead) -> dict[tuple[str, ...], PackageArmReading]:
    return {
        row.measures: row
        for row in (result.baseline, *result.singletons, *result.pairs, result.full)
    }


def _latent_oracle() -> dict[tuple[str, ...], int]:
    all_outcomes = {}
    for size in range(len(MAJORITY) + 1):
        for selected in permutations(MAJORITY, size):
            amount = Fraction(8)
            for action in selected:
                if action in ("a", "b") or amount >= Fraction("10.125"):
                    amount *= Fraction(9, 8)
            all_outcomes[selected] = int(amount >= Fraction("10.8"))
    return all_outcomes


def _duplicate_participant(store: FileSystemCAS, ref: ArtifactRef) -> None:
    original = read_executed_composition(store, ref)
    first, _, *tail = original.participants
    forged = original.model_copy(update={"participants": (first, first, *tail)})
    assert forged.candidate_ref == original.candidate_ref
    assert len(forged.participants) == len(original.participants)
    manifest = store.get_manifest(ref)
    mutant = store.put_json(
        forged.model_dump(mode="json"),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=manifest.inputs,
        ),
        return_selected_profile=True,
    )
    with pytest.raises(
        ValueError, match="composition_active_native_participant_denominator_mismatch"
    ):
        read_executed_composition(store, mutant)


def _selected_notice(
    root: Path, store: FileSystemCAS, result: PolicyPackageRead, name: str
) -> ArtifactRef:
    notices = TypeAdapter(tuple[ArtifactRef, ...]).validate_json(
        (root / "docket-notices.json").read_bytes()
    )
    for ref in notices:
        data = load_core_json_artifact(store, ref)
        target = data["target"]
        if (
            target["step_id"] == name
            and ArtifactRef.model_validate(target["policy_ref"]) == result.policy_ref
        ):
            return ref
    raise AssertionError(f"signed notice unavailable for {name}")


def _lose_notice(
    root: Path, store: FileSystemCAS, original: PolicyPackageRead, ref_path: Path
) -> PolicyPackageRead:
    notice = _selected_notice(root, store, original, "b")
    path, _ = store._paths(notice.artifact_id)
    parked = root / "notice-held-for-controlled-falsifier"
    assert not parked.exists()
    path.rename(parked)
    try:
        reread = _cli(root, "--read", ref_path)
    finally:
        parked.rename(path)
    assert reread.result_ref == original.result_ref
    assert (reread.full.status, reread.full.service_slots_used) == ("limited", 1)
    assert reread.residual.measures == ("a", "c")
    assert (reread.residual.status, reread.residual.service_slots_used) == ("admissible", 0)
    assert reread.held_measures == ("b",)
    assert reread.lost_service_slots == 1
    assert reread.legal[1].status in ("conditional", "unavailable")
    assert reread.legal[0] == original.legal[0]
    assert reread.legal[2] == original.legal[2]
    assert reread.request.legal_refs == original.request.legal_refs
    return reread


@pytest.mark.integration
def test_fresh_package_review_binds_capacity_hidden_orders_and_executable_residue(
    tmp_path: Path,
) -> None:
    """Compare all three-node subsets, fail closed on source loss, and verify the actual scopes."""
    retained = os.environ.get("POLISYOS_L0806_EVIDENCE_ROOT")
    root = Path(retained) if retained is not None else tmp_path
    if retained is not None:
        store = FileSystemCAS(root / "cas")
        requests = {
            name: PolicyPackageRequest.model_validate_json(
                (root / f"{name}-request.json").read_bytes()
            )
            for name in _NAMES
        }
        trust = PolicyPackageTrust.model_validate_json((root / "trust.json").read_bytes())
    else:
        store, requests, trust = _fixture(root)
    ref_paths = {name: root / f"{name}-ref.json" for name in requests}
    results = {}
    for name, request in requests.items():
        if name == "capacity_clash":
            initial = _cli(root, "--request", root / f"{name}-request.json")
            ref_paths[name].write_text(initial.result_ref.model_dump_json(indent=2))
            results[name] = _cli(root, "--read", ref_paths[name])
            assert results[name] == initial
        else:
            ref = execute_policy_package(store, request, trust=trust)
            ref_paths[name].write_text(ref.model_dump_json(indent=2))
            results[name] = read_policy_package(FileSystemCAS(root / "cas"), ref, trust=trust)
        (root / f"{name}-read.json").write_text(results[name].model_dump_json(indent=2))

    main = results["capacity_clash"]
    assert main.capacity_limit == 100
    assert tuple(arm.service_slots_used for arm in main.singletons) == (40,) * 3
    assert tuple(arm.service_slots_used for arm in main.pairs) == (80,) * 3
    assert all(arm.status == "admissible" for arm in (*main.singletons, *main.pairs))
    assert (main.full.status, main.full.service_slots_used, main.full.resource_state) == (
        "blocked",
        120,
        "exceeded",
    )
    assert (main.residual.status, main.residual.service_slots_used, main.lost_service_slots) == (
        "admissible",
        80,
        40,
    )
    assert main.residual.measures == ("a", "b")
    assert main.residual.composition_ref != main.full.composition_ref
    assert all(arm.hard_bounds[0].status == "compliant" for arm in _arms(main).values())
    assert all(row.status == "admissible" for row in main.legal)
    assert main.full.composition_ref is not None
    _duplicate_participant(store, main.full.composition_ref)

    dependent = results["capacity_dependency"]
    assert dependent.full.service_slots_used == 120
    assert dependent.singletons[1].unresolved_prerequisites == {"b": ("a",)}
    assert dependent.singletons[1].composition_ref is None
    assert (dependent.residual.measures, dependent.held_measures) == (("c",), ("a", "b"))
    assert dependent.residual.service_slots_used == 40
    assert dependent.lost_service_slots == 80

    forward, reverse = (results[name] for name in ORDERS)
    oracle = _latent_oracle()
    assert {key: value for key, value in oracle.items() if value} == {
        ("a", "b", "c"): 1,
        ("b", "a", "c"): 1,
    }
    for outcome, order in ((forward, MAJORITY), (reverse, ("c", "a", "b"))):
        for subset, arm in _arms(outcome).items():
            selected_order = tuple(item for item in order if item in subset)
            assert arm.service_slots_used == oracle[selected_order]
        assert outcome.full.status == "admissible"
        assert (
            tuple(row.additional_service_slots for row in outcome.pairwise_interactions) == (0,) * 3
        )
        assert outcome.triple_interaction is not None
        assert outcome.triple_interaction.additional_service_slots == oracle[order]
    assert forward.full.active_plan_nodes != reverse.full.active_plan_nodes

    blocked_link = _lose_notice(root, store, forward, ref_paths[ORDERS[0]])
    assert blocked_link.lost_interactions == (forward.triple_interaction,)
    repeated = _cli(root, "--read", ref_paths[ORDERS[0]])
    assert repeated == forward
    (root / "latent-forward-missing-notice.json").write_text(blocked_link.model_dump_json(indent=2))
    (root / "independent-oracle.json").write_text(
        json.dumps(
            {
                "capacity": {
                    "+".join(rows): 40 * len(rows)
                    for size in range(4)
                    for rows in combinations(MAJORITY, size)
                },
                "latent_order_completions": {
                    "+".join(order): result for order, result in oracle.items()
                },
            },
            indent=2,
            sort_keys=True,
        )
    )
