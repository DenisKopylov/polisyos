from __future__ import annotations

import copy
import faulthandler
import hashlib
import json
import os
import signal
import socket
import struct
import sys
import time
import types
import zipfile
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import asdict, replace
from functools import partial
from itertools import pairwise
from multiprocessing.connection import Connection
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from tools.quality.validation import check_layer3_gy_confidence_ledger as checker
from tools.quality.validation import layer3_gy_confidence_ledger_contract as adapter

POLICY_ENGINE_ROOT = Path(__file__).resolve().parents[3]
CATALOG_PATH = (
    POLICY_ENGINE_ROOT
    / "production_data/datasets_full_phase3full_20260327_183054/dataset_catalog.duckdb"
)
L5_PATH = (
    POLICY_ENGINE_ROOT
    / "production_data/canonical/local_data_20260501/ukraine_server_support_20260410/"
    "runtime_calibration_internals/calibration/d2/measurement_registry.json"
)
_CAPTURED_HOST = sys.__dict__.get("_polisyos_loaded_host_v1")
_LOCKED_CAPTURED_HOST_AVAILABLE = (
    type(_CAPTURED_HOST) is dict
    and _CAPTURED_HOST.get("phase") == "collecting"
    and _CAPTURED_HOST.get("native_capture_profile") == "locked_wheel_providers"
    and callable(_CAPTURED_HOST.get("launch_n11_worker"))
)


def _spawn_ready_then_stall(
    connection: Connection,
    *,
    profile_path: str,
    **_kwargs: object,
) -> None:
    """Spawn-safe E9 probe that reaches readiness but never objective work."""

    with Path(profile_path).open("w", encoding="utf-8") as profile_handle:
        faulthandler.register(signal.SIGUSR1, file=profile_handle, all_threads=True)
        connection.send({"kind": "worker_ready", "pid": os.getpid()})
        while True:
            pass


def _send_stage_result(
    connection: Connection,
    *,
    stage: str,
    result_role: str,
    ordinal_start: int,
    contract_bytes: bytes,
    cache_after_hits: int = 0,
) -> int:
    """Emit one exact objective stage followed by its result."""

    milestones = checker._expected_objective_milestones(stage)
    for offset, milestone in enumerate(milestones):
        connection.send(
            {
                "kind": "objective_progress",
                "stage": stage,
                "ordinal": ordinal_start + offset,
                "milestone": milestone,
            }
        )
    cache = {"hits": 0, "misses": 1, "maxsize": 4, "currsize": 1}
    connection.send(
        {
            "kind": "stage_result",
            "stage": stage,
            "result_role": result_role,
            "worker_pid": os.getpid(),
            "wall_time_seconds": 0.01,
            "contract_bytes": contract_bytes,
            "cache_before": cache,
            "cache_after_warmup": None,
            "cache_after_first": cache,
            "cache_after": {**cache, "hits": cache_after_hits},
        }
    )
    return ordinal_start + len(milestones)


@pytest.fixture(autouse=True)
def _clear_owner_bundle_cache() -> Iterator[None]:
    adapter.load_owner_bundle.cache_clear()
    yield
    adapter.load_owner_bundle.cache_clear()


def test_real_owner_bundle_projects_narrow_n10_and_n13b_evidence_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.quality.validation.layer3_gy_n13b_acquisition_contract import (
        N13bAcquisitionExecutorContract,
    )

    capstone_path = POLICY_ENGINE_ROOT / adapter.DEFAULT_N10_CAPSTONE
    n13b_path = POLICY_ENGINE_ROOT / adapter.DEFAULT_N13B_CONTRACT
    capstone = json.loads(capstone_path.read_text(encoding="utf-8"))
    n13b = N13bAcquisitionExecutorContract.model_validate_json(n13b_path.read_bytes())
    calls = {"n10": 0, "n13b": 0}
    first_inputs = _sealed_owner_inputs("sha256:" + "1" * 64)
    changed_inputs = _sealed_owner_inputs("sha256:" + "2" * 64)
    consumed_input_derivations = iter(
        (
            first_inputs,
            first_inputs,
            first_inputs,
            first_inputs,
            changed_inputs,
            changed_inputs,
        )
    )

    def recompute_n10(_: Path) -> dict[str, object]:
        calls["n10"] += 1
        return capstone

    def recompute_n13b(
        _: Path,
        *,
        catalog_path: Path,
        l5_path: Path,
    ) -> N13bAcquisitionExecutorContract:
        assert catalog_path == CATALOG_PATH.resolve()
        assert l5_path == L5_PATH.resolve()
        calls["n13b"] += 1
        return n13b

    monkeypatch.setattr(adapter, "_recompute_n10_capstone", recompute_n10)
    monkeypatch.setattr(adapter, "_recompute_n13b_contract", recompute_n13b)
    monkeypatch.setattr(
        adapter,
        "_owner_consumed_input_set",
        lambda *_args, **_kwargs: next(consumed_input_derivations),
    )

    first = adapter.load_owner_bundle(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    second = adapter.load_owner_bundle(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    changed = adapter.load_owner_bundle(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )

    assert first is second
    assert changed is not first
    assert calls == {"n10": 2, "n13b": 2}
    assert first.consumed_inputs == first_inputs
    assert changed.consumed_inputs == changed_inputs
    assert first.n10.route_count == 3
    assert tuple(row.witness_kind for row in first.n10.routes) == (
        "estimand_binding_refusal",
        "owner_acquisition_route",
        "owner_acquisition_route",
    )
    assert first.n10.witness_kind_counts == (
        ("estimand_binding_refusal", 1),
        ("owner_acquisition_route", 2),
    )
    assert first.n10.owner_data_gap_count == 0
    assert first.n13b.baseline_sha256 == adapter._file_sha256(CATALOG_PATH)
    assert first.n13b.l5_measurement_registry_sha256 == adapter._file_sha256(L5_PATH)
    assert first.n13b.journal_event_count == 52
    assert first.n13b.journal_request_count == 6
    assert first.n13b.live_attempt_count == 6
    assert first.n13b.raw_response_count == 3
    assert first.n13b.response_admitted_count == 0
    assert first.n13b.overlay_admitted_observation_count == 0
    assert first.n13b.passport_count == 0
    assert first.n13b.passports == ()
    assert first.n13b.terminal_without_response_count == 3
    assert first.n13b.world_growth_status == "no_growth"
    assert first.projection_sha256.startswith("sha256:")
    assert not hasattr(first, "n10_contract_sha256")
    assert not hasattr(first, "n13b_contract_sha256")


def test_owner_bundle_rejects_source_change_during_derivation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = tmp_path / "catalog.duckdb"
    l5 = tmp_path / "l5.json"
    catalog.write_bytes(b"catalog")
    l5.write_bytes(b"l5")
    inputs = iter(
        (
            _sealed_owner_inputs(
                "sha256:" + "1" * 64,
                member_id="owner-source",
                member_kind="source",
            ),
            _sealed_owner_inputs(
                "sha256:" + "2" * 64,
                member_id="owner-source",
                member_kind="source",
            ),
        )
    )
    monkeypatch.setattr(
        adapter,
        "_owner_consumed_input_set",
        lambda *_args, **_kwargs: next(inputs),
    )
    monkeypatch.setattr(adapter, "_load_owner_bundle_cached", lambda *_args: object())

    with pytest.raises(adapter.OwnerProjectionError) as exc_info:
        adapter.load_owner_bundle(
            tmp_path,
            catalog_path=catalog,
            l5_path=l5,
        )

    assert exc_info.value.code == "consumed_input_member_substituted"
    assert "source:owner-source" in exc_info.value.detail


def test_n10_recompute_bridge_preserves_only_self_describing_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N11 retains the safe replay diagnostic but still redacts arbitrary errors."""

    from polisyos.pdc import reconcile_gy_operational_leaves
    from polisyos.pdc._impl.gy_waist import GyOperationalReconciliationError
    from tools.quality.validation.check_layer3_gy_depth_n_universality_contract import (
        UniversalityContractError,
    )

    stored = {"route": "stable"}
    monkeypatch.setattr(adapter, "_read_json_mapping", lambda *args, **kwargs: stored)
    monkeypatch.setattr(adapter, "_validate_n10_payload", lambda payload: None)
    monkeypatch.setattr(adapter, "_extract_n10_route_projection", lambda payload: payload)
    typed_drift: GyOperationalReconciliationError | None = None
    try:
        reconcile_gy_operational_leaves(
            {"compiled_run": {"node_ref": "expected-secret"}},
            {"compiled_run": {"node_ref": "observed-secret"}},
            recording_role="education",
            admission_arm="migrated",
            require_exact_match=True,
        )
    except GyOperationalReconciliationError as exc:
        typed_drift = exc
    assert typed_drift is not None
    safe_detail = "authority_source_controlled_replay_recording_drift:" + typed_drift.safe_detail

    def _raise_safe_drift(_: Path) -> dict[str, object]:
        raise UniversalityContractError("sk-outer-secret", replay_drift=typed_drift)

    monkeypatch.setattr(adapter, "_build_n10_cached_payload", _raise_safe_drift)
    with pytest.raises(adapter.OwnerProjectionError) as exc_info:
        adapter._recompute_n10_capstone(POLICY_ENGINE_ROOT)

    assert exc_info.value.code == "n10_capstone_recompute_failed"
    assert exc_info.value.detail == safe_detail
    assert "sk-outer-secret" not in str(exc_info.value)
    assert "expected-secret" not in str(exc_info.value)
    assert "observed-secret" not in str(exc_info.value)

    def _raise_forged_drift(_: Path) -> dict[str, object]:
        raise UniversalityContractError(
            "authority_source_controlled_replay_recording_drift:sk-forged-secret"
        )

    monkeypatch.setattr(adapter, "_build_n10_cached_payload", _raise_forged_drift)
    with pytest.raises(adapter.OwnerProjectionError) as forged_exc:
        adapter._recompute_n10_capstone(POLICY_ENGINE_ROOT)

    assert forged_exc.value.detail == "UniversalityContractError"
    assert "sk-forged-secret" not in str(forged_exc.value)

    class _ForgedReplayDrift:
        safe_detail = "sk-forged-object-secret"

    def _raise_forged_object(_: Path) -> dict[str, object]:
        raise UniversalityContractError(
            "ignored",
            replay_drift=_ForgedReplayDrift(),  # type: ignore[arg-type]
        )

    monkeypatch.setattr(adapter, "_build_n10_cached_payload", _raise_forged_object)
    with pytest.raises(adapter.OwnerProjectionError) as forged_object_exc:
        adapter._recompute_n10_capstone(POLICY_ENGINE_ROOT)

    assert forged_object_exc.value.detail == "TypeError"
    assert "sk-forged-object-secret" not in str(forged_object_exc.value)

    def _raise_arbitrary(_: Path) -> dict[str, object]:
        raise RuntimeError("sk-arbitrary-secret")

    monkeypatch.setattr(adapter, "_build_n10_cached_payload", _raise_arbitrary)
    with pytest.raises(adapter.OwnerProjectionError) as arbitrary_exc:
        adapter._recompute_n10_capstone(POLICY_ENGINE_ROOT)

    assert arbitrary_exc.value.detail == "RuntimeError"
    assert "sk-arbitrary-secret" not in str(arbitrary_exc.value)


def _sealed_owner_inputs(
    identity: str,
    *,
    member_id: str = "outside-old-context-key",
    member_kind: str = "environment",
) -> object:
    """Create only a declared-basis cache fixture, never purpose-authority admission."""
    from polisyos.runtime.quality.authority import (
        ConsumedInputMember,
        SameInputClosure,
        seal_consumed_input_set,
    )

    closure = SameInputClosure(
        closure_id="gy-n11-owner-inputs",
        status="closed",
        run_id="gy-n11",
        job_id="owner-bundle",
        tenant_id="policy-engine",
        closure_sha256="sha256:" + "1" * 64,
    )
    return seal_consumed_input_set(
        closure=closure,
        purpose="declared_basis_cache_equality",
        members=(
            ConsumedInputMember(
                member_id=member_id,
                member_kind=member_kind,
                declared_identity=identity,
                resolved_identity=identity,
                predicate_class="recomputed",
            ),
        ),
    )


def _candidate_n10_source(
    tmp_path: Path,
) -> tuple[Path, Path, object]:
    """Create one disjoint candidate workspace and its linked selected data owner."""

    from tools.quality.validation.substrate_source_context import (
        CandidateSubstrateSourceContext,
    )

    code_root = tmp_path / "candidate-policy-engine"
    code_root.mkdir()
    owner_root = tmp_path / "selected-owner"
    data_root = owner_root / "production_data"
    data_root.mkdir(parents=True)
    (data_root / "manifest.json").write_text(
        '{"schema_version":"candidate-source-manifest.v1"}',
        encoding="utf-8",
    )
    (code_root / "production_data").symlink_to(data_root, target_is_directory=True)
    workspace = tmp_path / "candidate-workspace"
    workspace.mkdir()
    context = CandidateSubstrateSourceContext.from_code_root(
        code_root,
        workspace_root=workspace,
    )
    candidate = workspace / "n10-current-candidate.json"
    candidate.write_text('{"version":"initial"}', encoding="utf-8")
    return code_root, candidate, context


def test_owner_bundle_rejects_consumed_input_change_during_derivation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing a declared member is a named input mismatch, not value drift."""

    catalog = tmp_path / "catalog.duckdb"
    l5 = tmp_path / "l5.json"
    catalog.write_bytes(b"catalog")
    l5.write_bytes(b"l5")
    inputs = iter(
        (
            _sealed_owner_inputs("sha256:" + "1" * 64),
            _sealed_owner_inputs("sha256:" + "2" * 64),
        )
    )
    monkeypatch.setattr(
        adapter,
        "_owner_consumed_input_set",
        lambda *_args, **_kwargs: next(inputs),
    )
    monkeypatch.setattr(adapter, "_load_owner_bundle_cached", lambda *_args: object())

    with pytest.raises(adapter.OwnerProjectionError) as exc_info:
        adapter.load_owner_bundle(
            tmp_path,
            catalog_path=catalog,
            l5_path=l5,
        )

    assert exc_info.value.code == "consumed_input_member_substituted"
    assert "environment:outside-old-context-key" in exc_info.value.detail


def test_n10_cache_fence_generically_binds_every_declared_source_ref(tmp_path: Path) -> None:
    first = tmp_path / "owners/first.json"
    second = tmp_path / "owners/second.toml"
    first.parent.mkdir(parents=True)
    first.write_text('{"value":1}', encoding="utf-8")
    second.write_text("value = 2\n", encoding="utf-8")
    source_refs = {
        "first_owner": first.relative_to(tmp_path).as_posix(),
        "novel_future_owner": second.relative_to(tmp_path).as_posix(),
        "first_owner_sha256": "sha256:" + "1" * 64,
    }
    payload = {
        "source_refs": source_refs,
        "provenance_stability": {"source_refs": dict(source_refs)},
    }

    before = adapter._n10_declared_source_fence(tmp_path, payload)
    second.write_text("value = 3\n", encoding="utf-8")
    after = adapter._n10_declared_source_fence(tmp_path, payload)

    assert before != after
    assert {key for key, _value in after} == {
        "n10_source_ref:first_owner",
        "n10_source_ref:first_owner_sha256",
        "n10_source_ref:novel_future_owner",
    }


def test_n10_cache_fence_rejects_divergent_source_ref_projections(tmp_path: Path) -> None:
    payload = {
        "source_refs": {"owner": "owners/first.json"},
        "provenance_stability": {"source_refs": {"owner": "owners/other.json"}},
    }

    with pytest.raises(adapter.OwnerProjectionError) as exc_info:
        adapter._n10_declared_source_fence(tmp_path, payload)

    assert exc_info.value.code == "n10_source_refs_projection_drift"


def test_n10_recomputation_rejects_route_projection_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capstone_path = tmp_path / adapter.DEFAULT_N10_CAPSTONE
    capstone_path.parent.mkdir(parents=True)
    capstone_path.write_text('{"owner":"stored"}', encoding="utf-8")
    monkeypatch.setattr(adapter, "_validate_n10_payload", lambda _: None)
    monkeypatch.setattr(
        adapter,
        "_extract_n10_route_projection",
        lambda payload: payload["owner"],
    )
    monkeypatch.setattr(
        adapter,
        "_build_n10_cached_payload",
        lambda _: {"owner": "recomputed"},
    )

    with pytest.raises(adapter.OwnerProjectionError) as exc_info:
        adapter._recompute_n10_capstone(tmp_path)

    assert exc_info.value.code == "n10_capstone_route_projection_drift"


def test_n10_recomputation_ignores_fields_outside_the_declared_route_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capstone_path = tmp_path / adapter.DEFAULT_N10_CAPSTONE
    capstone_path.parent.mkdir(parents=True)
    capstone_path.write_text(
        '{"route":"stable","outside_projection":"stored"}',
        encoding="utf-8",
    )
    monkeypatch.setattr(adapter, "_validate_n10_payload", lambda _: None)
    monkeypatch.setattr(
        adapter,
        "_extract_n10_route_projection",
        lambda payload: payload["route"],
    )
    monkeypatch.setattr(
        adapter,
        "_build_n10_cached_payload",
        lambda _: {"route": "stable", "outside_projection": "recomputed"},
    )

    assert adapter._recompute_n10_capstone(tmp_path) == {
        "route": "stable",
        "outside_projection": "recomputed",
    }


def test_current_n10_candidate_rejects_old_migration_before_owner_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Candidate-only N10 rejects migrated bodies before the expensive current replay."""
    from tools.quality.validation import check_layer3_gy_depth_n_universality_contract as depth

    repo_root, candidate_path, source_context = _candidate_n10_source(tmp_path)
    candidate_path.write_bytes((POLICY_ENGINE_ROOT / depth.OUTPUT_PATH).read_bytes())
    monkeypatch.setattr(
        adapter,
        "_build_n10_cached_payload",
        lambda *_args, **_kwargs: pytest.fail("legacy candidate reached owner replay"),
    )

    with pytest.raises(adapter.OwnerProjectionError) as failure:
        adapter._recompute_n10_capstone(
            repo_root,
            candidate_path=candidate_path,
            source_context=source_context,
        )

    assert failure.value.code == "n10_candidate_static_admission_failed"
    assert "compiler_recording_current_schema_mismatch" in failure.value.detail
    assert "current_proof_legacy_authority_receipt_present" in failure.value.detail


def test_current_n10_candidate_replays_without_comparing_historical_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The selected full candidate is owner-replayed as a new current version."""
    from tools.quality.validation import check_layer3_gy_depth_n_universality_contract as depth

    repo_root, candidate_path, source_context = _candidate_n10_source(tmp_path)
    validated_contexts: list[object | None] = []
    replay_arguments: list[tuple[Path | None, object | None]] = []
    monkeypatch.setattr(depth, "current_depth_candidate_admission_issues", lambda _payload: [])

    def validate_candidate(
        _payload: object,
        *,
        source_context: object | None = None,
    ) -> None:
        validated_contexts.append(source_context)

    def replay_candidate(
        _root: Path,
        *,
        candidate_path: Path | None = None,
        source_context: object | None = None,
        retained_scratch_root: Path | None = None,
    ) -> dict[str, str]:
        assert retained_scratch_root is None
        replay_arguments.append((candidate_path, source_context))
        return {"version": "current-owner-output"}

    monkeypatch.setattr(adapter, "_validate_n10_payload", validate_candidate)
    monkeypatch.setattr(adapter, "_build_n10_cached_payload", replay_candidate)

    result = adapter._recompute_n10_capstone(
        repo_root,
        candidate_path=candidate_path,
        source_context=source_context,
    )

    assert result == {"version": "current-owner-output"}
    assert validated_contexts == [source_context, source_context]
    assert replay_arguments == [(candidate_path.resolve(), source_context)]


def test_current_n10_candidate_rejects_content_change_during_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A candidate changed while the current owner reads it cannot be accepted."""
    from tools.quality.validation import check_layer3_gy_depth_n_universality_contract as depth

    repo_root, candidate_path, source_context = _candidate_n10_source(tmp_path)
    monkeypatch.setattr(depth, "current_depth_candidate_admission_issues", lambda _payload: [])
    monkeypatch.setattr(adapter, "_validate_n10_payload", lambda *_args, **_kwargs: None)

    def change_candidate(
        _root: Path,
        *,
        candidate_path: Path | None = None,
        **_kwargs: object,
    ) -> dict[str, str]:
        assert candidate_path is not None
        candidate_path.write_text('{"version":"changed-during-replay"}', encoding="utf-8")
        return {"version": "current-owner-output"}

    monkeypatch.setattr(adapter, "_build_n10_cached_payload", change_candidate)

    with pytest.raises(adapter.OwnerProjectionError) as failure:
        adapter._recompute_n10_capstone(
            repo_root,
            candidate_path=candidate_path,
            source_context=source_context,
        )

    assert failure.value.code == "n10_candidate_source_changed_during_recomputation"


@pytest.mark.parametrize("mutate_candidate", [False, True])
def test_current_n10_owner_bundle_bypasses_shared_cache_and_rechecks_context_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutate_candidate: bool,
) -> None:
    """Candidate bundles bypass the frozen cache and compare the exact path/context inputs."""
    from types import SimpleNamespace

    repo_root, candidate_path, source_context = _candidate_n10_source(tmp_path)
    catalog_path = tmp_path / "catalog.duckdb"
    l5_path = tmp_path / "l5.json"
    catalog_path.write_bytes(b"catalog")
    l5_path.write_text("{}", encoding="utf-8")
    input_calls: list[tuple[Path, object]] = []

    def measured_inputs(
        _root: Path,
        *,
        catalog_path: Path,
        l5_path: Path,
        n10_candidate_path: Path | None = None,
        source_context: object | None = None,
    ) -> object:
        assert catalog_path.is_file() and l5_path.is_file()
        assert n10_candidate_path is not None
        assert source_context is not None
        input_calls.append((n10_candidate_path, source_context))
        candidate_sha256 = adapter._file_sha256(n10_candidate_path)
        identity = adapter._content_sha256(
            {
                "candidate_sha256": candidate_sha256,
                "source_manifest_sha256": source_context.manifest_sha256,
                "candidate_path": n10_candidate_path.relative_to(
                    source_context.workspace_root
                ).as_posix(),
            }
        )
        return _sealed_owner_inputs(
            identity,
            member_id="n10-current-candidate",
            member_kind="artifact",
        )

    monkeypatch.setattr(adapter, "_owner_consumed_input_set", measured_inputs)
    monkeypatch.setattr(
        adapter,
        "_load_owner_bundle_cached",
        lambda *_args, **_kwargs: pytest.fail("candidate reused the shared owner cache"),
    )

    def build_candidate(_root: Path, **kwargs: object) -> object:
        if mutate_candidate:
            candidate_path.write_text('{"version":"changed-after-build"}', encoding="utf-8")
        return SimpleNamespace(consumed_inputs=kwargs["consumed_inputs"])

    monkeypatch.setattr(adapter, "_load_owner_bundle_for_candidate", build_candidate)
    cache_before = adapter.owner_bundle_cache_stats()
    if mutate_candidate:
        with pytest.raises(adapter.OwnerProjectionError) as failure:
            adapter.load_owner_bundle(
                repo_root,
                catalog_path=catalog_path,
                l5_path=l5_path,
                n10_candidate_path=candidate_path,
                source_context=source_context,
            )
        assert "consumed_input" in str(failure.value)
    else:
        result = adapter.load_owner_bundle(
            repo_root,
            catalog_path=catalog_path,
            l5_path=l5_path,
            n10_candidate_path=candidate_path,
            source_context=source_context,
        )
        assert result.consumed_inputs is not None
    assert len(input_calls) == 2
    assert all(path == candidate_path for path, _context in input_calls)
    assert all(context is source_context for _path, context in input_calls)
    assert adapter.owner_bundle_cache_stats() == cache_before


def test_current_n13b_selection_rejects_historical_inputs_and_command_drift(
    tmp_path: Path,
) -> None:
    """Do not silently interpret the first attempt as current accounting."""
    from tools.quality.validation.layer3_gy_n13b_acquisition_contract import (
        DEFAULT_N13B_CONTRACT,
        N13bAcquisitionExecutorContract,
    )

    adapter._require_n13b_lineage(POLICY_ENGINE_ROOT)
    historical = N13bAcquisitionExecutorContract.model_validate_json(
        (POLICY_ENGINE_ROOT / DEFAULT_N13B_CONTRACT).read_bytes()
    )
    assert historical.journal.request_count == 5
    assert historical.journal.raw_response_count == 2
    current = N13bAcquisitionExecutorContract.model_validate_json(
        (POLICY_ENGINE_ROOT / adapter.DEFAULT_N13B_CONTRACT).read_bytes()
    )
    assert current.journal.journal_ref == f"repo://{adapter.DEFAULT_N13B_JOURNAL.as_posix()}"
    assert current.journal.request_count == 6
    assert current.journal.raw_response_count == 3
    assert current.journal.response_admitted_count == 0
    trace = adapter._read_reentry_trace(POLICY_ENGINE_ROOT)
    capstone = json.loads((POLICY_ENGINE_ROOT / adapter.DEFAULT_N10_CAPSTONE).read_bytes())
    routes = adapter._project_n10(capstone)
    adapter._require_n13b_projection_coherence(contract=current, trace=trace, n10=routes)
    with pytest.raises(adapter.OwnerProjectionError, match="n13b_reentry_projection_drift"):
        adapter._require_n13b_projection_coherence(contract=historical, trace=trace, n10=routes)

    registry = tmp_path / adapter.DEFAULT_GENERATED_ARTIFACTS
    registry.parent.mkdir(parents=True)
    original = (POLICY_ENGINE_ROOT / adapter.DEFAULT_GENERATED_ARTIFACTS).read_bytes()
    altered = original.replace(
        b"--write --metadata-lineage-ordinal 2", b"--write --metadata-lineage-ordinal 1"
    )
    assert altered != original
    registry.write_bytes(altered)
    with pytest.raises(adapter.OwnerProjectionError, match="n13b_lineage_selection_mismatch"):
        adapter._recompute_n13b_contract(tmp_path, catalog_path=CATALOG_PATH, l5_path=L5_PATH)


def test_both_n13b_stores_fence_content_but_not_empty_coordination_files(
    tmp_path: Path,
) -> None:
    """Opening a CAS cannot age the seal. Unrelated files and nonempty locks still do."""
    for store in (adapter.DEFAULT_N13B_CAS, adapter._N13B_ACCEPTANCE_CAS):
        directory = tmp_path / store
        root = directory / "artifacts/ownership/transactions"
        (root / "locks").mkdir(parents=True)
        content = directory / "payload"
        content.write_bytes(b"before")
        before = adapter._directory_fence(directory, repo_root=tmp_path)
        assert len(before) == 1
        assert adapter._owner_record_member_kind(before[0][0]) == "filesystem"
        lock = root / "locks/stripe-16.lock"
        lock.touch()
        (root / "root.lock").touch()
        assert adapter._directory_fence(directory, repo_root=tmp_path) == before
        lock.write_bytes(b"nonempty")
        assert adapter._directory_fence(directory, repo_root=tmp_path) != before
        lock.write_bytes(b"")
        foreign = root / "locks/stripe-64.lock"
        foreign.touch()
        assert adapter._directory_fence(directory, repo_root=tmp_path) != before
        foreign.unlink()
        alias = directory.parent / f"{directory.name}.alias"
        alias.hardlink_to(lock)
        assert adapter._directory_fence(directory, repo_root=tmp_path) != before
        lock.unlink()
        lock.symlink_to(alias)
        assert adapter._directory_fence(directory, repo_root=tmp_path) != before
        lock.unlink()
        alias.unlink()
        assert adapter._directory_fence(directory, repo_root=tmp_path) == before
        content.write_bytes(b"after")
        assert adapter._directory_fence(directory, repo_root=tmp_path) != before


def test_n13b_recomputation_ignores_fields_outside_declared_accounting_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = _fake_n13b_contract(outside_projection="stored")
    recomputed = _fake_n13b_contract(outside_projection="recomputed")
    _stub_n13b_recomputation(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        stored=stored,
        recomputed=recomputed,
    )

    assert (
        adapter._recompute_n13b_contract(
            tmp_path,
            catalog_path=tmp_path / "catalog.duckdb",
            l5_path=tmp_path / "l5.json",
        )
        is recomputed
    )


def test_n13b_recomputation_rejects_declared_accounting_projection_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = _fake_n13b_contract(authority_projection_sha256="sha256:" + "1" * 64)
    recomputed = _fake_n13b_contract(authority_projection_sha256="sha256:" + "2" * 64)
    _stub_n13b_recomputation(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        stored=stored,
        recomputed=recomputed,
    )

    with pytest.raises(adapter.OwnerProjectionError) as exc_info:
        adapter._recompute_n13b_contract(
            tmp_path,
            catalog_path=tmp_path / "catalog.duckdb",
            l5_path=tmp_path / "l5.json",
        )

    assert exc_info.value.code == "n13b_accounting_projection_drift"


def test_n10_cached_owner_primes_provenance_before_async_capstone_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.quality.validation import (
        check_layer3_gy_depth_n_universality_contract as n10_owner,
    )

    calls: list[str] = []
    observed_roots: list[Path | None] = []

    def check_provenance_stability(repo_root: Path) -> dict[str, str]:
        assert repo_root == POLICY_ENGINE_ROOT
        calls.append("provenance")
        return {"status": "stable"}

    def build_live_payload(
        repo_root: Path,
        *,
        lane: str,
        retained_scratch_root: Path | None = None,
    ) -> dict[str, str]:
        assert repo_root == POLICY_ENGINE_ROOT
        assert lane == "cached"
        calls.append("capstone")
        observed_roots.append(retained_scratch_root)
        return {"owner": "recomputed"}

    monkeypatch.setattr(
        n10_owner,
        "check_provenance_stability",
        check_provenance_stability,
    )
    monkeypatch.setattr(n10_owner, "build_live_payload", build_live_payload)

    assert adapter._build_n10_cached_payload(POLICY_ENGINE_ROOT) == {"owner": "recomputed"}
    retained_root = tmp_path.resolve()
    assert adapter._build_n10_cached_payload(
        POLICY_ENGINE_ROOT,
        retained_scratch_root=retained_root,
    ) == {"owner": "recomputed"}
    assert calls == ["provenance", "capstone", "provenance", "capstone"]
    assert observed_roots == [None, retained_root]


def test_nonzero_admission_state_without_enumerable_passports_fails_closed(
    tmp_path: Path,
) -> None:
    from tools.quality.validation.layer3_gy_n13b_reentry import OverlayStateProjection

    state = OverlayStateProjection(
        overlay_ref=("repo://architecture/policy_design_case/layer3_gy_acquisition_overlay.duckdb"),
        exists=False,
        content_sha256=None,
        epoch_count=0,
        registration_count=0,
        admitted_observation_count=0,
    )

    with pytest.raises(adapter.OwnerProjectionError) as exc_info:
        adapter._load_revalidated_passports(
            repo_root=tmp_path,
            catalog_path=tmp_path / "catalog.duckdb",
            l5_path=tmp_path / "l5.json",
            overlay_state=state,
            expected_response_admitted_count=1,
        )

    assert exc_info.value.code == "n13b_admission_passports_unenumerable"


def test_enumerated_passport_is_revalidated_before_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.core import artifacts
    from polisyos.data_forge.read_api import catalog as catalog_read_api
    from polisyos.runtime.quality import acquisition_executor as admission_owner
    from tools.quality.validation.layer3_gy_n13b_reentry import OverlayStateProjection

    overlay = tmp_path / "architecture/policy_design_case/layer3_gy_acquisition_overlay.duckdb"
    overlay.parent.mkdir(parents=True)
    overlay.write_bytes(b"content-bound-overlay")
    passport_payload = {"evidence": "owner-bound"}
    passport_id = "passport:sha256:" + ("1" * 64)

    class Result:
        def __init__(self, value: object) -> None:
            self.value = value

        def fetchone(self) -> tuple[int]:
            assert isinstance(self.value, int)
            return (self.value,)

        def fetchall(self) -> list[tuple[object, ...]]:
            assert isinstance(self.value, list)
            return self.value

    class Connection:
        def execute(self, statement: str) -> Result:
            if "FROM acquisition_epochs" in statement:
                return Result(1)
            if "FROM acquisition_registrations" in statement:
                return Result(1)
            if "FROM acquisition_overlay.ds_observations" in statement:
                return Result(2)
            return Result(
                [
                    (
                        passport_id,
                        1,
                        adapter._content_sha256(passport_payload),
                        json.dumps(passport_payload),
                    )
                ]
            )

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        catalog_read_api,
        "open_catalog_read_session",
        lambda *_args, **_kwargs: Connection(),
    )
    monkeypatch.setattr(
        catalog_read_api,
        "CanonicalAcquisitionAuthority",
        SimpleNamespace(from_provision=lambda **_kwargs: object()),
    )
    calls: list[object] = []
    reader = SimpleNamespace()
    opened_roots: list[Path] = []
    received_readers: list[object] = []

    def open_existing_read_only(_cls: type[object], root: Path) -> object:
        opened_roots.append(root)
        return reader

    monkeypatch.setattr(
        artifacts.FileSystemCAS,
        "open_existing_read_only",
        classmethod(open_existing_read_only),
    )
    parsed_passport = SimpleNamespace(
        passport_id=passport_id,
        epoch_id=1,
        variable_id="government.balance",
        source_lane="live_fetch",
        observation_class="observed",
        authority_entry_id="entry-1",
        authority_provision_id="acquisition-authority-provision:sha256:" + ("2" * 64),
        authority_registry_content_sha256="sha256:" + ("3" * 64),
        raw_evidence_ref=SimpleNamespace(event_sha256="sha256:" + ("4" * 64)),
        raw_artifact_id="sha256:" + ("5" * 64),
        source_watermark="sha256:" + ("6" * 64),
        status="admitted",
        rejection_codes=(),
    )
    monkeypatch.setattr(
        admission_owner.AdmissionPassport,
        "model_validate",
        classmethod(lambda _cls, payload: parsed_passport if payload == passport_payload else None),
    )

    def revalidate(
        passport: object,
        *,
        artifact_store: object,
        authority: object,
    ) -> SimpleNamespace:
        del authority
        calls.append(passport)
        received_readers.append(artifact_store)
        return parsed_passport

    monkeypatch.setattr(admission_owner, "revalidate_admission_passport", revalidate)
    state = OverlayStateProjection(
        overlay_ref=("repo://architecture/policy_design_case/layer3_gy_acquisition_overlay.duckdb"),
        exists=True,
        content_sha256=adapter._file_sha256(overlay),
        epoch_count=1,
        registration_count=1,
        admitted_observation_count=2,
    )

    rows = adapter._load_revalidated_passports(
        repo_root=tmp_path,
        catalog_path=tmp_path / "catalog.duckdb",
        l5_path=tmp_path / "l5.json",
        overlay_state=state,
        expected_response_admitted_count=1,
    )

    assert calls == [parsed_passport]
    assert opened_roots == [tmp_path / adapter.DEFAULT_N13B_CAS]
    assert received_readers == [reader]
    assert len(rows) == 1
    assert rows[0].passport_id == passport_id
    assert rows[0].status == "admitted"


@pytest.mark.parametrize("value", ["1", 1.0, True, None])
def test_overlay_database_counts_reject_coercible_non_integer_values(value: object) -> None:
    with pytest.raises(adapter.OwnerProjectionError) as exc_info:
        adapter._strict_db_int(value, field="epoch_count")

    assert exc_info.value.code == "n13b_overlay_row_wire_invalid"


def test_real_capstone_and_admission_denominator_are_accounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)

    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )

    assert contract.accounted_run.n10_route_count == 3
    assert contract.accounted_run.owner_acquisition_route_count == 2
    assert contract.accounted_run.estimand_binding_refusal_count == 1
    assert contract.accounted_run.owner_data_gap_count == 0
    assert contract.accounted_run.n13b_attempt_count == 6
    assert contract.accounted_run.n13b_raw_response_count == 3
    assert contract.accounted_run.n13b_admission_count == 0
    assert contract.accounted_run.n13b_passport_count == 0
    assert len(contract.accounted_run.evidence_rows) == 3
    assert all(row.deterministic_proof for row in contract.accounted_run.evidence_rows)
    assert all(not row.eligible_for_promotion for row in contract.accounted_run.evidence_rows)
    assert contract.accounted_run.total_spend_numerator == 0
    assert contract.conformance_run.total_spend_numerator > 0
    assert contract.conformance_run.eligible_for_promotion is False
    assert contract.n9_promotion_projection.promotion_rows == ()
    assert checker.validate_payload(contract, expected=contract)["status"] == "pass"


def test_n11_required_nullable_null_survives_all_projection_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = checker.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER
    contract = _projection_witness_contract(monkeypatch)

    construction = owner.artifact_projection(contract)
    route = construction["owner_bundle_projection"]["n10"]["routes"][0]
    assert "row_addressable_variable" in route
    assert route["row_addressable_variable"] is None
    assert checker.validate_payload(contract, expected=contract) == {
        "status": "pass",
        "issues": [],
    }

    serialized = checker.contract_bytes(contract)
    serialized_payload = json.loads(serialized)
    serialized_route = serialized_payload["owner_bundle_projection"]["n10"]["routes"][0]
    assert "row_addressable_variable" in serialized_route
    assert serialized_route["row_addressable_variable"] is None
    reparsed = checker._parse_contract_bytes(serialized)
    assert checker.contract_bytes(reparsed) == serialized

    assert {
        (rule.applies_to, rule.reason): rule.top_level_fields for rule in owner.exclusion_rules
    } == {
        (
            "artifact_and_identity",
            "non_governing_verification_identity",
        ): frozenset(
            {
                "comparison_content_hash",
                "comparison_projection_schema_version",
                "comparison_rule_version",
            }
        ),
        ("identity_only", "recursive_self_identity"): frozenset({"artifact_content_hash"}),
    }


def test_n11_construction_and_validation_share_identity_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = checker.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER
    contract = _projection_witness_contract(monkeypatch)

    assert contract.artifact_content_hash == checker.gy_content_hash(
        owner.identity_projection(contract)
    )
    assert checker.validate_payload(contract, expected=contract) == {
        "status": "pass",
        "issues": [],
    }


def test_n11_non_null_comparison_identity_remains_diagnosable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = checker.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER
    contract = _projection_witness_contract(monkeypatch)
    payload = contract.model_dump(mode="json", exclude_none=False)
    payload["comparison_content_hash"] = "sha256:" + "f" * 64
    payload["artifact_content_hash"] = checker.gy_content_hash(owner.identity_projection(payload))

    report = checker.validate_payload(payload)

    assert report["status"] == "fail"
    assert "confidence_verification_projection_remains_governing" in {
        issue["code"] for issue in report["issues"]
    }


@pytest.mark.parametrize(
    "field",
    [
        "comparison_content_hash",
        "comparison_projection_schema_version",
        "comparison_rule_version",
    ],
)
def test_n11_explicit_null_comparison_identity_fails_both_intakes(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
) -> None:
    owner = checker.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER
    contract = _projection_witness_contract(monkeypatch)
    payload = owner.artifact_projection(contract)
    payload[field] = None

    report = checker.validate_payload(payload)

    assert report["status"] == "fail"
    assert "confidence_verification_projection_remains_governing" in {
        issue["code"] for issue in report["issues"]
    }
    with pytest.raises(
        RuntimeError,
        match="confidence_verification_projection_remains_governing",
    ):
        checker._parse_contract_bytes(json.dumps(payload).encode("utf-8"))


def test_n11_round_trip_preserves_complete_required_null_denominator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = checker.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER
    contract = _projection_witness_contract(monkeypatch)
    artifact_payload = owner.artifact_projection(contract)
    required_null_paths: list[tuple[str | int, ...]] = []
    for path in _null_leaf_paths(artifact_payload):
        without_null = copy.deepcopy(artifact_payload)
        _delete_path(without_null, path)
        try:
            checker.FrozenConfidenceLedgerContract.model_validate(without_null)
        except checker.ValidationError as exc:
            if any(
                tuple(error["loc"]) == path and error["type"] == "missing" for error in exc.errors()
            ):
                required_null_paths.append(path)

    serialized = checker.contract_bytes(contract)
    serialized_payload = json.loads(serialized)
    reparsed = checker._parse_contract_bytes(serialized)
    reparsed_payload = owner.artifact_projection(reparsed)
    artifact_null_paths = set(_null_leaf_paths(artifact_payload))
    assert artifact_null_paths == set(_null_leaf_paths(serialized_payload))
    assert artifact_null_paths == set(_null_leaf_paths(reparsed_payload))
    assert len(required_null_paths) == 36
    for path in required_null_paths:
        assert _path_value(serialized_payload, path) is None
        assert _path_value(reparsed_payload, path) is None
    assert checker.contract_bytes(reparsed) == serialized


def test_n11_absent_required_nullable_member_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = checker.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER
    contract = _projection_witness_contract(monkeypatch)
    payload = owner.artifact_projection(contract)
    missing_path = (
        "owner_bundle_projection",
        "n10",
        "routes",
        0,
        "row_addressable_variable",
    )
    _delete_path(payload, missing_path)
    checker._set_confidence_contract_identities(payload)

    report = checker.validate_payload(payload)

    assert report["status"] == "fail"
    assert report["issues"][0]["code"] == "schema_invalid"
    assert (
        "owner_bundle_projection.n10.routes.0.row_addressable_variable"
        in report["issues"][0]["error"]
    )
    assert "type=missing" in report["issues"][0]["error"]
    with pytest.raises(RuntimeError, match="schema_invalid") as exc_info:
        checker._parse_contract_bytes(json.dumps(payload).encode("utf-8"))
    assert isinstance(exc_info.value.__cause__, checker.ValidationError)


@pytest.mark.parametrize(
    ("mutation", "location", "error_type"),
    [
        ("unknown", "unexpected_nullable", "extra_forbidden"),
        (
            "malformed",
            "universality.unseen_instrument_probe.execution_ordinal",
            "none_required",
        ),
        (
            "coercible",
            "accounted_run.n10_route_count",
            "int_type",
        ),
    ],
)
def test_n11_unknown_or_malformed_representation_stays_governing(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    location: str,
    error_type: str,
) -> None:
    owner = checker.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER
    contract = _projection_witness_contract(monkeypatch)
    payload = owner.artifact_projection(contract)
    if mutation == "unknown":
        payload["unexpected_nullable"] = None
        checker._set_confidence_contract_identities(payload)
    elif mutation == "malformed":
        payload["universality"]["unseen_instrument_probe"]["execution_ordinal"] = "null"
        checker._set_confidence_contract_identities(payload)
    else:
        payload["accounted_run"]["n10_route_count"] = "3"

    report = checker.validate_payload(payload)

    assert report["status"] == "fail"
    assert report["issues"][0]["code"] == "schema_invalid"
    assert location in report["issues"][0]["error"]
    assert f"type={error_type}" in report["issues"][0]["error"]
    with pytest.raises(RuntimeError, match="schema_invalid"):
        checker._parse_contract_bytes(json.dumps(payload).encode("utf-8"))


def test_real_accounting_uses_ledger_hash_for_unicode_owner_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.fabric.data_plane import content_sha256

    bundle = _warm_bundle(monkeypatch)
    unicode_route = replace(
        bundle.n10.routes[0],
        candidate_ref="n10-candidate://дані",
    )
    route_values = asdict(unicode_route)
    route_values.pop("projection_sha256")
    unicode_route = replace(
        unicode_route,
        projection_sha256=content_sha256(route_values),
    )
    unicode_n10 = replace(
        bundle.n10,
        routes=(unicode_route, *bundle.n10.routes[1:]),
    )
    n10_values = asdict(unicode_n10)
    n10_values.pop("projection_sha256")
    unicode_n10 = replace(
        unicode_n10,
        projection_sha256=content_sha256(n10_values),
    )
    unicode_bundle = replace(
        bundle,
        n10=unicode_n10,
        projection_sha256=content_sha256(
            {
                "n10": asdict(unicode_n10),
                "n13b": asdict(bundle.n13b),
                "consumed_inputs": bundle.consumed_inputs.model_dump(mode="json"),
            }
        ),
    )
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: unicode_bundle)

    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )

    row = next(
        item
        for item in contract.accounted_run.evidence_rows
        if item.certificate_ref == f"n10-route://{unicode_route.route_id}"
    )
    assert row.execution_status == "executed"
    assert row.supports_obligation is True
    assert row.owner_projection_hash is not None
    report = checker.validate_payload(contract, expected=contract)
    assert report["status"] == "pass", report["issues"]


def test_confidence_contract_keeps_comparison_identity_non_governing() -> None:
    payload = json.loads((POLICY_ENGINE_ROOT / checker.OUTPUT_PATH).read_text(encoding="utf-8"))
    shifted = copy.deepcopy(payload)
    projection = shifted["real_ledger_projection"]
    projection["deployment_identity"] = "policy-engine-deployment:sha256:" + "f" * 64
    projection["projection_hash"] = checker._ledger_content_hash(
        {key: value for key, value in projection.items() if key != "projection_hash"}
    )
    checker._set_confidence_contract_identities(payload)
    checker._set_confidence_contract_identities(shifted)

    comparison_fields = checker.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER.exclusion_rule(
        reason="non_governing_verification_identity"
    ).top_level_fields
    assert comparison_fields.isdisjoint(payload)
    assert comparison_fields.isdisjoint(shifted)
    assert payload["artifact_content_hash"] != shifted["artifact_content_hash"]


@pytest.mark.parametrize(
    ("field", "forged_value"),
    [
        ("owner_ref", "attacker.FakeOwner"),
        ("verifier_ref", "attacker.FakeVerifier"),
        ("obligation_class", "value"),
    ],
)
def test_real_owner_route_relabel_fails_before_accounting(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    forged_value: str,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    registry = checker.load_confidence_ledger_registry(POLICY_ENGINE_ROOT / checker.REGISTRY_PATH)
    payload = registry.source_payload()
    route = next(
        item
        for item in payload["certificate_class_routes"]
        if item["certificate_class"] == "owner_acquisition_route"
    )
    route[field] = forged_value
    forged_registry = checker.load_confidence_ledger_registry(payload)
    monkeypatch.setattr(
        checker,
        "load_confidence_ledger_registry",
        lambda *_args, **_kwargs: forged_registry,
    )
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
    session_calls = 0

    def forbid_session(*_args: object, **_kwargs: object) -> None:
        nonlocal session_calls
        session_calls += 1
        raise AssertionError("ledger_session_opened_before_owner_contract_validation")

    monkeypatch.setattr(
        checker.ConfidenceLedgerSession,
        "_for_verification",
        classmethod(forbid_session),
    )

    with pytest.raises(ValueError, match="owner_certificate_route_contract_mismatch"):
        checker.build_live_contract(
            POLICY_ENGINE_ROOT,
            catalog_path=CATALOG_PATH,
            l5_path=L5_PATH,
        )

    assert session_calls == 0


def test_required_real_owner_route_cannot_be_deleted() -> None:
    registry = checker.load_confidence_ledger_registry(POLICY_ENGINE_ROOT / checker.REGISTRY_PATH)
    payload = registry.source_payload()
    payload["certificate_class_routes"] = [
        item
        for item in payload["certificate_class_routes"]
        if item["certificate_class"] != "admission_passport"
    ]
    missing = checker.load_confidence_ledger_registry(payload)

    with pytest.raises(ValueError, match="owner_certificate_route_contract_missing"):
        checker._bind_code_owned_owner_certificate_routes(missing)


def test_unowned_real_owner_kernel_route_cannot_extend_denominator() -> None:
    registry = checker.load_confidence_ledger_registry(POLICY_ENGINE_ROOT / checker.REGISTRY_PATH)
    payload = registry.source_payload()
    payload["certificate_class_routes"].append(
        {
            "certificate_class": "unowned_n10_refusal_class",
            "instrument_id": "deterministic_owner_proof",
            "obligation_class": "data",
            "certificate_role": "refusal",
            "claim_polarity": "confident_wrong_refusal",
            "owner_ref": (
                "tools.quality.validation.layer3_gy_n13a_acquisition_census."
                "extract_route_projection"
            ),
            "verifier_kernel_id": "n10_route_projection_recompute_v1",
            "verifier_ref": (
                "tools.quality.validation."
                "check_layer3_gy_depth_n_universality_contract.validate_payload"
            ),
        }
    )
    unowned = checker.load_confidence_ledger_registry(payload)

    with pytest.raises(ValueError, match="owner_certificate_route_contract_unowned"):
        checker._bind_code_owned_owner_certificate_routes(unowned)


def test_new_data_only_instrument_is_accounted_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)

    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )

    definition = next(
        item
        for item in contract.registry_projection.instruments
        if item.instrument_id == "deterministic_refusal_certificate"
    )
    row = next(
        item
        for item in contract.accounted_run.evidence_rows
        if item.certificate_class == "estimand_binding_refusal"
    )
    check = next(
        item
        for item in contract.real_ledger_projection.checks
        if item.check_projection_hash == row.check_projection_hash
    )

    assert definition.instrument_family == "proof_carrying_refusal_certificate"
    assert row.instrument_id == definition.instrument_id
    assert check.instrument_id == definition.instrument_id
    assert check.owner_binding is not None
    assert check.owner_binding.owner_projection_hash == row.owner_projection_hash
    assert definition.instrument_id in contract.universality.real_accounted_instrument_ids
    assert checker.validate_payload(contract, expected=contract)["status"] == "pass"


def test_unseen_instrument_probe_is_a_recorded_zero_spend_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)

    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )

    probe = contract.universality.unseen_instrument_probe
    assert probe.instrument_id == "__n11_unregistered_instrument_probe__"
    assert probe.refusal_code == "unknown_instrument"
    assert probe.execution_status == "refused"
    assert probe.outcome == "preflight_refusal"
    assert probe.event_count == 1
    assert probe.check_count == 1
    assert probe.execution_ordinal is None
    assert probe.schedule_query_index is None
    assert probe.execution_id is None
    assert probe.spend_numerator == 0
    assert probe.total_spend_numerator == 0
    assert probe.supports_obligation is False
    assert probe.eligible_for_promotion is False
    assert checker.validate_payload(contract, expected=contract)["status"] == "pass"


def test_projection_edges_bind_owner_declared_scopes_and_hashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )

    n10_edge, n13b_edge, accounted_edge, n9_edge, n12_edge = contract.projection_edges
    assert n10_edge.producer_scope == bundle.n10.source_projection_scope
    assert n10_edge.producer_scope == "capstone_acquisition_routes"
    assert n10_edge.producer_projection_hash == bundle.n10.source_projection_sha256
    assert n10_edge.consumer_projection_hash == contract.real_ledger_projection.projection_hash
    assert n13b_edge.producer_scope == bundle.n13b.source_accounting_projection_scope
    assert n13b_edge.producer_projection_hash == (bundle.n13b.source_accounting_projection_sha256)
    assert n13b_edge.consumer_projection_hash == contract.real_ledger_projection.projection_hash
    assert accounted_edge.producer_scope == contract.real_ledger_projection.projection_scope
    assert (
        accounted_edge.producer_projection_hash == contract.real_ledger_projection.projection_hash
    )
    assert accounted_edge.consumer_projection_hash == contract.accounted_run.projection_hash
    assert n9_edge.producer_scope == contract.real_ledger_projection.projection_scope
    assert n9_edge.producer_projection_hash == contract.real_ledger_projection.projection_hash
    assert n9_edge.consumer_projection_hash == contract.n9_promotion_projection.projection_hash
    assert (
        n12_edge.consumer_projection_hash == contract.n12_epoch_reference_projection.projection_hash
    )


def test_zero_mass_schedule_projection_uses_non_strict_total_bound() -> None:
    registry = checker.load_confidence_ledger_registry(POLICY_ENGINE_ROOT / checker.REGISTRY_PATH)
    payload = registry.source_payload()
    payload["schedule_profiles"].append(
        {
            "profile_id": "zero_mass_basel_square",
            "proof_kernel_id": "basel_square_v1",
            "mass": {"numerator": 0, "denominator": 1},
        }
    )
    payload["policy"]["default_schedule_profile_id"] = "zero_mass_basel_square"

    projection = checker._build_registry_projection(
        checker.load_confidence_ledger_registry(payload)
    )

    assert projection.selected_schedule_proof.declared_mass.numerator == 0
    assert (
        projection.selected_schedule_proof.total_mass_relation
        == "sum_t executable_weight_t <= declared_mass <= 1"
    )


@pytest.mark.parametrize(
    ("projection_key", "field", "value", "expected_code"),
    [
        (
            "n9_promotion_projection",
            "authority_provenance",
            "canonical_repo",
            "frozen_authority_provenance_drift",
        ),
        (
            "n12_epoch_reference_projection",
            "deployment_identity",
            "policy-engine-deployment:sha256:" + "7" * 64,
            "projection_deployment_identity_drift",
        ),
        (
            "n9_promotion_projection",
            "scope_anchor_ref",
            "sha256:" + "7" * 64,
            "real_scope_anchor_binding_drift",
        ),
        (
            "n12_epoch_reference_projection",
            "scope_anchor_ref",
            "sha256:" + "7" * 64,
            "real_scope_anchor_binding_drift",
        ),
        (
            "real_ledger_projection",
            "projection_scope",
            "n11_conformance_append_lineage",
            "semantic_projection_scope_authority_drift",
        ),
        (
            "conformance_ledger_projection",
            "projection_scope",
            "n11_real_accounting_append_lineage",
            "semantic_projection_scope_authority_drift",
        ),
    ],
)
def test_rehashed_projection_authority_fields_turn_red(
    monkeypatch: pytest.MonkeyPatch,
    projection_key: str,
    field: str,
    value: str,
    expected_code: str,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    payload = json.loads(checker.contract_bytes(contract))
    projection = payload[projection_key]
    projection[field] = value
    projection["projection_hash"] = checker._ledger_content_hash(
        {key: item for key, item in projection.items() if key != "projection_hash"}
    )
    checker._set_confidence_contract_identities(payload)

    report = checker.validate_payload(payload)

    assert report["status"] == "fail"
    assert expected_code in {issue["code"] for issue in report["issues"]}


def test_stale_real_n9_and_n12_owner_projection_hashes_turn_red(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    payload = json.loads(checker.contract_bytes(contract))
    owner_bundle = payload["owner_bundle_projection"]
    previous_owner_hash = owner_bundle["projection_sha256"]
    projections = (
        "real_ledger_projection",
        "n9_promotion_projection",
        "n12_epoch_reference_projection",
    )
    previous_scope_bindings = {
        key: (
            payload[key]["risk_scope"]["owner_projection_hash"],
            payload[key]["scope_id"],
            payload[key]["scope_anchor_ref"],
        )
        for key in projections
    }
    assert all(binding[0] == previous_owner_hash for binding in previous_scope_bindings.values())

    n13b = owner_bundle["n13b"]
    n13b["journal_projection_sha256"] = "sha256:" + "7" * 64
    n13b["projection_sha256"] = adapter._content_sha256(
        {key: value for key, value in n13b.items() if key != "projection_sha256"}
    )
    owner_bundle["projection_sha256"] = adapter._content_sha256(
        {
            "n10": owner_bundle["n10"],
            "n13b": owner_bundle["n13b"],
            "consumed_inputs": owner_bundle["consumed_inputs"],
        }
    )
    assert owner_bundle["projection_sha256"] != previous_owner_hash
    for key in projections:
        assert (
            payload[key]["risk_scope"]["owner_projection_hash"],
            payload[key]["scope_id"],
            payload[key]["scope_anchor_ref"],
        ) == previous_scope_bindings[key]
        projection = payload[key]
        assert projection["projection_hash"] == checker._ledger_content_hash(
            {field: value for field, value in projection.items() if field != "projection_hash"}
        )

    checker._set_confidence_contract_identities(payload)

    report = checker.validate_payload(payload)

    issue_codes = {issue["code"] for issue in report["issues"]}
    assert report["status"] == "fail"
    assert issue_codes == {
        "semantic_projection_scope_authority_drift",
        "real_scope_anchor_binding_drift",
    }


def test_n12_root_binding_is_independent_of_n9_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    payload = json.loads(checker.contract_bytes(contract))
    n9 = payload["n9_promotion_projection"]
    n9["risk_scope"]["model_ref"] = "sha256:" + "7" * 64
    n9["projection_hash"] = checker._ledger_content_hash(
        {key: item for key, item in n9.items() if key != "projection_hash"}
    )
    checker._set_confidence_contract_identities(payload)

    report = checker.validate_payload(payload)

    assert report["status"] == "fail"
    assert "real_scope_anchor_binding_drift" in {issue["code"] for issue in report["issues"]}
    assert payload["n12_epoch_reference_projection"]["model_ref"] == (
        contract.n12_epoch_reference_projection.model_ref
    )


def test_rehashed_projection_edge_hash_turns_red(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    payload = json.loads(checker.contract_bytes(contract))
    payload["projection_edges"][0]["producer_projection_hash"] = "sha256:" + "7" * 64
    checker._set_confidence_contract_identities(payload)

    report = checker.validate_payload(payload)

    assert report["status"] == "fail"
    assert "projection_edge_binding_drift" in {issue["code"] for issue in report["issues"]}


def test_confidence_ledger_writer_is_byte_stable_and_corruptions_turn_red(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
    first = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    second = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )

    assert checker.contract_bytes(first) == checker.contract_bytes(second)
    corruption_report = checker.corrupt_field_drift_check(first)
    assert corruption_report["status"] == "pass"
    assert tuple(row["case_id"] for row in corruption_report["results"]) == (
        checker.CORRUPT_FIELD_MUTATION_IDS
    )
    assert all(
        "artifact_content_hash_drift" not in {issue["code"] for issue in row["issues"]}
        for row in corruption_report["results"]
    )


def test_frozen_artifact_excludes_physical_ledger_identities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )

    def keys(value: object) -> set[str]:
        if isinstance(value, dict):
            return set(value).union(*(keys(item) for item in value.values()))
        if isinstance(value, list):
            return set().union(*(keys(item) for item in value))
        return set()

    artifact_keys = keys(json.loads(checker.contract_bytes(contract)))
    assert artifact_keys.isdisjoint(
        {
            "owner_invocation_lock_identity",
            "owner_invocation_claim_id",
            "ledger_root_id",
            "ledger_root_ref",
            "event_id",
            "event_ref",
            "check_id",
            "receipt_id",
            "precheck_history_hash",
            "claim_execution_binding_hash",
            "verifier_projection_hash",
        }
    )


def test_one_process_closeout_records_effective_config_and_stage_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _warm_bundle(monkeypatch)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    output = tmp_path / "confidence-ledger.json"
    output.write_bytes(checker.contract_bytes(contract))
    stats = iter(
        (
            {"hits": 0, "misses": 0, "maxsize": 4, "currsize": 0},
            {"hits": 0, "misses": 1, "maxsize": 4, "currsize": 1},
            {"hits": 1, "misses": 1, "maxsize": 4, "currsize": 1},
            {"hits": 2, "misses": 1, "maxsize": 4, "currsize": 1},
        )
    )
    monkeypatch.setattr(checker, "owner_bundle_cache_stats", lambda: next(stats))
    monkeypatch.setenv("JAX_PLATFORMS", "cpu")

    report = checker._run_one_process_closeout(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        output=output,
        cold=False,
        _process_start_method="fork",
    )

    assert not report["issues"], report["issues"]
    assert report["status"] == "pass"
    assert report["effective_config"]["jax_platforms"] == "cpu"
    assert report["effective_config"]["catalog_sha256"].startswith("sha256:")
    assert report["effective_config"]["l5_sha256"].startswith("sha256:")
    assert report["worker_pid"] > 0
    assert report["cache_after_warmup"]["hits"] == 0
    assert report["cache_after_first"]["hits"] == 1
    assert report["cache_after_second"]["hits"] == 2
    objective_rows = [
        row for row in report["stage_heartbeats"] if row["event"] == "objective_progress"
    ]
    assert objective_rows
    ordinals = [row["objective_progress_ordinal"] for row in objective_rows]
    assert ordinals == sorted(set(ordinals))
    assert all(row["process_cpu_seconds"] is None for row in objective_rows)
    cpu_rows = [row for row in report["stage_heartbeats"] if row["event"] == "cpu_heartbeat"]
    assert cpu_rows
    assert all(row["objective_progress_ordinal"] is None for row in cpu_rows)
    assert all(row["within_two_x_historical"] for row in report["historical_stage_comparison"])


def test_cpu_burning_worker_without_objective_progress_is_profiled_and_terminated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.004)
    monkeypatch.setitem(
        checker._HISTORICAL_STAGE_SECONDS,
        "cold_owner_derivation",
        0.05,
    )

    def cpu_burning_stage(*_args: object, **_kwargs: object) -> object:
        while True:
            pass

    monkeypatch.setattr(checker, "build_live_contract", cpu_burning_stage)
    monkeypatch.setenv("JAX_PLATFORMS", "cpu")

    report = checker._run_one_process_closeout(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        output=tmp_path / "never-written.json",
        cold=True,
        _process_start_method="fork",
    )

    assert report["status"] == "fail"
    assert report["worker_terminated"] is True
    assert report["byte_stable_passes"] == 0
    assert report["second_pass_started"] is False
    assert report["worker_profile"]["captured"] is True
    assert "cpu_burning_stage" in report["worker_profile"]["stack_trace"]
    assert {row["event"] for row in report["stage_heartbeats"]} >= {
        "objective_progress",
        "cpu_heartbeat",
        "terminated",
    }
    assert any(
        issue["code"] == "historical_stage_two_x_profiling_stop" for issue in report["issues"]
    )


def test_worker_that_never_reaches_ready_is_terminated_after_two_x(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.003)
    monkeypatch.setitem(
        checker._HISTORICAL_STAGE_SECONDS,
        "cold_owner_derivation",
        0.05,
    )

    def never_ready(*, profile_path: str, **_kwargs: object) -> None:
        with Path(profile_path).open("w", encoding="utf-8") as profile_handle:
            faulthandler.register(signal.SIGUSR1, file=profile_handle, all_threads=True)
            while True:
                pass

    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        worker_target=never_ready,
    )

    assert result["profiling_stop"] is True
    assert result["worker_terminated"] is True
    assert result["worker_profile"]["captured"] is True
    assert result["second_pass_started"] is False


def test_readiness_cpu_heartbeats_do_not_reset_objective_stall_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.003)
    monkeypatch.setitem(
        checker._HISTORICAL_STAGE_SECONDS,
        "cold_owner_derivation",
        0.05,
    )

    def readiness_only(
        connection: Connection,
        *,
        profile_path: str,
        **_kwargs: object,
    ) -> None:
        with Path(profile_path).open("w", encoding="utf-8") as profile_handle:
            faulthandler.register(signal.SIGUSR1, file=profile_handle, all_threads=True)
            connection.send({"kind": "worker_ready", "pid": os.getpid()})
            while True:
                pass

    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        worker_target=readiness_only,
    )

    assert result["profiling_stop"] is True
    assert result["worker_terminated"] is True
    assert result["second_pass_started"] is False


def test_production_spawn_worker_is_killable_before_objective_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    monkeypatch.setitem(
        checker._HISTORICAL_STAGE_SECONDS,
        "cold_owner_derivation",
        0.1,
    )

    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="spawn",
        worker_target=_spawn_ready_then_stall,
    )

    assert result["profiling_stop"] is True
    assert result["worker_terminated"] is True
    assert result["second_pass_started"] is False


def test_immediate_worker_exit_is_terminal_not_a_two_x_stall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.003)
    monkeypatch.setitem(
        checker._HISTORICAL_STAGE_SECONDS,
        "cold_owner_derivation",
        0.5,
    )

    started = time.monotonic()
    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="spawn",
        worker_target=dict,
    )

    assert time.monotonic() - started < 30.0
    assert result["profiling_stop"] is False
    assert result["worker_error"]["code"] == "closeout_worker_exited_early"
    assert result["stage_wall_times"]["worker_startup"] > 0
    assert result["bootstrap_verified"] is True
    assert result["process_group_clean"] is True


@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "worker_ready", "pid": "1"},
        {"kind": "worker_ready", "pid": True},
        {"kind": "worker_ready", "pid": 1, "extra": "forbidden"},
        {
            "kind": "objective_progress",
            "stage": "cold_owner_derivation",
            "ordinal": "1",
            "milestone": "stage_started",
        },
        {
            "kind": "stage_result",
            "stage": "cold_owner_derivation",
            "result_role": "first",
            "worker_pid": 1,
            "wall_time_seconds": "0.1",
            "contract_bytes": b"bytes",
            "cache_before": {"hits": 0, "misses": 1, "maxsize": 4, "currsize": 1},
            "cache_after_warmup": None,
            "cache_after_first": None,
            "cache_after": {"hits": 0, "misses": 1, "maxsize": 4, "currsize": 1},
        },
        {
            "kind": "stage_result",
            "stage": "cold_owner_derivation",
            "result_role": "first",
            "worker_pid": 1,
            "wall_time_seconds": float("nan"),
            "contract_bytes": [1, 2, 3],
            "cache_before": {"hits": 0, "misses": 1, "maxsize": 4, "currsize": 1},
            "cache_after_warmup": None,
            "cache_after_first": None,
            "cache_after": {"hits": 0, "misses": 1, "maxsize": 4, "currsize": 1},
        },
        ["not", "a", "message"],
    ],
)
def test_worker_wire_rejects_coercible_extra_and_non_mapping_values(payload: object) -> None:
    with pytest.raises(checker.ValidationError):
        checker._validated_worker_message(payload)


def test_non_mapping_worker_message_fails_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.003)

    def invalid_wire(connection: Connection, **_kwargs: object) -> None:
        connection.send(["not", "a", "message"])
        while True:
            pass

    started = time.monotonic()
    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        worker_target=invalid_wire,
    )

    assert time.monotonic() - started < 1.0
    assert result["worker_error"]["code"] == "closeout_worker_wire_invalid"
    assert result["process_group_clean"] is True


def test_prebootstrap_stall_is_typed_as_worker_startup_without_profile_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.003)
    monkeypatch.setitem(checker._HISTORICAL_STAGE_SECONDS, "worker_startup", 0.03)

    def prebootstrap_stall(**_kwargs: object) -> None:
        while True:
            pass

    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        _bootstrap_target=prebootstrap_stall,
    )

    assert result["stop_stage"] == "worker_startup"
    assert result["bootstrap_verified"] is False
    assert result["worker_profile"]["status"] == "profile_handler_not_ready"
    assert result["worker_profile"]["signal_sent"] is False
    assert result["process_group_clean"] is True


def test_bootstrap_requires_profile_readiness_and_verified_process_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.003)

    def forged_bootstrap(connection: Connection, **_kwargs: object) -> None:
        pid = os.getpid()
        connection.send(
            {
                "kind": "worker_bootstrap",
                "pid": pid,
                "pgid": pid,
                "profiling_ready": False,
            }
        )
        while True:
            pass

    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        _bootstrap_target=forged_bootstrap,
    )

    assert result["worker_error"]["code"] == "closeout_worker_bootstrap_invalid"
    assert result["verified_pgid"] is None
    assert result["process_group_clean"] is True


@pytest.mark.parametrize("mode", ["objective_before_ready", "duplicate_ready"])
def test_worker_readiness_order_is_fail_closed(mode: str) -> None:
    def invalid_order(connection: Connection, **_kwargs: object) -> None:
        pid = os.getpid()
        if mode == "duplicate_ready":
            connection.send({"kind": "worker_ready", "pid": pid})
            connection.send({"kind": "worker_ready", "pid": pid})
        else:
            connection.send(
                {
                    "kind": "objective_progress",
                    "stage": "cold_owner_derivation",
                    "ordinal": 1,
                    "milestone": "stage_started",
                }
            )
        while True:
            pass

    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        worker_target=invalid_order,
    )

    assert result["worker_error"]["code"] in {
        "closeout_worker_readiness_order_invalid",
        "closeout_worker_readiness_protocol_error",
    }
    assert result["process_group_clean"] is True


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX process groups")
@pytest.mark.parametrize("mode", ["leader_stalls", "leader_exits"])
def test_worker_group_cleanup_leaves_no_descendants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.003)
    monkeypatch.setitem(checker._HISTORICAL_STAGE_SECONDS, "cold_owner_derivation", 0.03)
    descendant_path = tmp_path / f"{mode}.pid"

    def process_tree(connection: Connection, **_kwargs: object) -> None:
        descendant = os.fork()
        if descendant == 0:
            descendant_path.write_text(str(os.getpid()), encoding="utf-8")
            while True:
                signal.pause()
        deadline = time.monotonic() + 1.0
        while not descendant_path.exists() and time.monotonic() < deadline:
            time.sleep(0.001)
        connection.send({"kind": "worker_ready", "pid": os.getpid()})
        if mode == "leader_stalls":
            while True:
                pass

    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        worker_target=process_tree,
    )
    descendant_pid = int(descendant_path.read_text(encoding="utf-8"))
    try:
        deadline = time.monotonic() + 2.0
        descendant_exists = True
        while descendant_exists and time.monotonic() < deadline:
            try:
                os.kill(descendant_pid, 0)
            except ProcessLookupError:
                descendant_exists = False
            else:
                time.sleep(0.01)
        assert descendant_exists is False
        assert result["verified_pgid"] == result["worker_pid"]
        assert result["process_group_clean"] is True
    finally:
        with suppress(ProcessLookupError):
            os.kill(descendant_pid, signal.SIGKILL)


def test_first_stage_result_then_eof_fails_without_starting_second_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.003)
    monkeypatch.setitem(
        checker._HISTORICAL_STAGE_SECONDS,
        "cold_owner_derivation",
        0.05,
    )

    def first_result_then_exit(
        connection: Connection,
        **_kwargs: object,
    ) -> None:
        pid = os.getpid()
        connection.send({"kind": "worker_ready", "pid": pid})
        for ordinal, milestone in enumerate(
            checker._expected_objective_milestones("cold_owner_derivation"),
            start=1,
        ):
            connection.send(
                {
                    "kind": "objective_progress",
                    "stage": "cold_owner_derivation",
                    "ordinal": ordinal,
                    "milestone": milestone,
                }
            )
        cache = {"hits": 0, "misses": 1, "maxsize": 4, "currsize": 1}
        connection.send(
            {
                "kind": "stage_result",
                "stage": "cold_owner_derivation",
                "result_role": "first",
                "worker_pid": pid,
                "wall_time_seconds": 0.01,
                "contract_bytes": b"first-only",
                "cache_before": cache,
                "cache_after_warmup": None,
                "cache_after_first": cache,
                "cache_after": cache,
            }
        )

    started = time.monotonic()
    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        worker_target=first_result_then_exit,
    )

    assert time.monotonic() - started < 1.0
    assert result["profiling_stop"] is False
    assert result["second_pass_started"] is False
    assert result["worker_error"]["code"] in {
        "closeout_worker_exited_early",
        "closeout_worker_command_channel_closed",
    }


def test_final_stage_result_then_eof_is_not_worker_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.003)

    def final_result_then_exit(
        connection: Connection,
        **_kwargs: object,
    ) -> None:
        connection.send({"kind": "worker_ready", "pid": os.getpid()})
        next_ordinal = _send_stage_result(
            connection,
            stage="cold_owner_derivation",
            result_role="first",
            ordinal_start=1,
            contract_bytes=b"stable",
        )
        assert connection.recv() == {"command": "run_second_pass"}
        _send_stage_result(
            connection,
            stage="cache_hit_derivation",
            result_role="second",
            ordinal_start=next_ordinal,
            contract_bytes=b"stable",
        )

    started = time.monotonic()
    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        worker_target=final_result_then_exit,
    )

    assert time.monotonic() - started < 1.0
    assert result["profiling_stop"] is False
    assert result["second_pass_started"] is True
    assert result["worker_error"]["code"] == "closeout_worker_exited_early"


def test_queued_worker_complete_before_eof_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.003)

    def complete_then_exit(
        connection: Connection,
        **_kwargs: object,
    ) -> None:
        connection.send({"kind": "worker_ready", "pid": os.getpid()})
        next_ordinal = _send_stage_result(
            connection,
            stage="cold_owner_derivation",
            result_role="first",
            ordinal_start=1,
            contract_bytes=b"stable",
        )
        assert connection.recv() == {"command": "run_second_pass"}
        _send_stage_result(
            connection,
            stage="cache_hit_derivation",
            result_role="second",
            ordinal_start=next_ordinal,
            contract_bytes=b"stable",
        )
        connection.send({"kind": "worker_complete", "pid": os.getpid()})

    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        worker_target=complete_then_exit,
    )

    assert result["profiling_stop"] is False
    assert result["worker_error"] is None
    assert result["first_bytes"] == result["second_bytes"] == b"stable"


def _spawn_worker_with_terminal_outcome(
    connection: Connection,
    *,
    payload: bytes,
    outcome: str,
    finalization_path: Path,
    **_kwargs: object,
) -> None:
    pid = os.getpid()
    if outcome in {"clean_exit", "reported_error"}:
        os.write(1, b"worker diagnostic on inherited stdout\n")
    connection.send({"kind": "worker_ready", "pid": pid})
    next_ordinal = _send_stage_result(
        connection,
        stage="cold_owner_derivation",
        result_role="first",
        ordinal_start=1,
        contract_bytes=payload,
    )
    assert connection.recv() == {"command": "run_second_pass"}
    _send_stage_result(
        connection,
        stage="cache_hit_derivation",
        result_role="second",
        ordinal_start=next_ordinal,
        contract_bytes=payload,
        cache_after_hits=0 if outcome == "cache_miss" else 1,
    )
    if outcome == "missing_completion":
        return
    connection.send({"kind": "worker_complete", "pid": pid})
    if outcome == "reported_error":
        raise RuntimeError("worker finalization failed")
    if outcome == "large_reported_error":
        with socket.socket(fileno=os.dup(connection.fileno())) as channel:
            channel.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
        raise RuntimeError("x" * 32768)
    if outcome == "empty_frame":
        connection.send_bytes(b"")
        return
    if outcome in {"truncated_frame", "partial_stall"}:
        header = struct.pack("!i", 32768)
        assert os.write(connection.fileno(), header) == len(header)
        if outcome == "partial_stall":
            time.sleep(6.0)
        return
    if outcome == "nonzero_exit":
        os._exit(7)
    if outcome == "stalled_exit":
        while True:
            signal.pause()
    time.sleep(0.08)
    finalization_path.write_text(str(pid), encoding="utf-8")


@pytest.mark.parametrize(
    ("mode", "outcome", "expected_issue"),
    [
        ("--write", "clean_exit", None),
        ("--write", "missing_completion", "closeout_worker_exited_early"),
        ("--write", "reported_error", "closeout_worker_error"),
        ("--write", "large_reported_error", "closeout_worker_error"),
        ("--write", "empty_frame", "closeout_worker_wire_invalid"),
        ("--write", "truncated_frame", "closeout_worker_wire_invalid"),
        ("--write", "partial_stall", "closeout_worker_exit_timeout"),
        ("--write", "nonzero_exit", "closeout_worker_exit_failed"),
        ("--write", "stalled_exit", "closeout_worker_exit_timeout"),
        ("--write", "cache_miss", "owner_bundle_cache_hit_missing"),
        ("--write", "semantic_failure", "fixture_semantic_check_failed"),
        ("--write", "corruption_failure", "fixture_corruption_check_failed"),
        ("--check", "reported_error", "closeout_worker_error"),
        ("--check", "stored_drift", "confidence_ledger_contract_drift"),
    ],
)
def test_closeout_cli_requires_clean_worker_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    mode: str,
    outcome: str,
    expected_issue: str | None,
) -> None:
    """Use the actual supervisor and writer with a small, typed spawned worker."""

    payload = (POLICY_ENGINE_ROOT / checker.OUTPUT_PATH).read_bytes()
    output = tmp_path / "confidence-ledger.json"
    previous_bytes = payload + b"\n" if mode == "--write" or outcome == "stored_drift" else payload
    if outcome != "nonzero_exit":
        output.write_bytes(previous_bytes)
    inputs = tmp_path / "unused-owner-input"
    inputs.write_bytes(b"worker lifecycle fixture")
    finalization = tmp_path / "finalized-pid"
    worker_target = partial(
        _spawn_worker_with_terminal_outcome,
        payload=payload,
        outcome=outcome,
        finalization_path=finalization,
    )
    run_worker = checker._run_closeout_worker

    def fixture_worker(*args: object, **kwargs: object) -> dict[str, object]:
        kwargs["authority_worker"] = False
        return run_worker(*args, **kwargs)

    monkeypatch.setattr(
        checker,
        "_run_closeout_worker",
        partial(fixture_worker, worker_target=worker_target),
    )

    # Scope this check to process finalization and actual artifact publication.
    def validate_candidate(
        candidate: object, *, expected: checker.FrozenConfidenceLedgerContract
    ) -> dict[str, object]:
        assert candidate == expected
        assert checker.contract_bytes(expected) == payload
        if outcome == "nonzero_exit":
            assert not output.exists()
        else:
            assert output.read_bytes() == previous_bytes
        issues = (
            [{"code": "fixture_semantic_check_failed"}] if outcome == "semantic_failure" else []
        )
        return {"issues": issues}

    monkeypatch.setattr(checker, "validate_payload", validate_candidate)
    corruption_issues = (
        [{"code": "fixture_corruption_check_failed"}] if outcome == "corruption_failure" else []
    )
    monkeypatch.setattr(
        checker,
        "corrupt_field_drift_check",
        lambda _contract: {"issues": corruption_issues},
    )

    exit_code = checker.main(
        [
            mode,
            "--repo-root",
            str(POLICY_ENGINE_ROOT),
            "--catalog-path",
            str(inputs),
            "--l5-path",
            str(inputs),
            "--output",
            str(output),
            "--output-format",
            "json",
        ]
    )
    captured = capfd.readouterr()
    report = json.loads(captured.out)
    if outcome in {"clean_exit", "reported_error"}:
        assert "worker diagnostic on inherited stdout" in captured.err

    if mode == "--write":
        assert report["process_group_clean"] is True
        assert report["worker_pid"] == report["verified_pgid"]
        assert any(
            row["progress"] == "two_pass_worker_complete" for row in report["stage_heartbeats"]
        ) == (outcome in {"clean_exit", "cache_miss", "semantic_failure", "corruption_failure"})
    if expected_issue is None:
        assert exit_code == 0, report["issues"]
        assert output.read_bytes() == payload
        assert int(finalization.read_text(encoding="utf-8")) == report["worker_pid"]
    else:
        if outcome == "nonzero_exit":
            assert not output.exists()
        else:
            assert output.read_bytes() == previous_bytes
        assert exit_code == 1
        issues = {issue["code"]: issue for issue in report["issues"]}
        assert expected_issue in issues
        if outcome == "reported_error" and mode == "--write":
            assert issues[expected_issue]["detail"] == "worker finalization failed"
            assert "RuntimeError: worker finalization failed" in issues[expected_issue]["traceback"]
        if outcome == "large_reported_error":
            assert issues[expected_issue]["detail"] == "x" * 32768
            assert "RuntimeError: " + "x" * 32768 in issues[expected_issue]["traceback"]
        if outcome == "nonzero_exit":
            assert issues[expected_issue]["exit_code"] == 7
        if outcome in {"stalled_exit", "partial_stall"}:
            assert report["worker_terminated"] is True
            assert report["worker_profile"]["captured"] is True


@pytest.mark.parametrize(
    ("second_ordinal", "second_milestone"),
    [
        (1, "confidence_registry_loaded"),
        (2, "owner_pre_derivation_fence_started"),
    ],
    ids=("duplicate_ordinal", "skipped_phase"),
)
def test_invalid_objective_sequence_is_rejected(
    second_ordinal: int,
    second_milestone: str,
) -> None:
    def invalid_sequence(
        connection: Connection,
        **_kwargs: object,
    ) -> None:
        connection.send({"kind": "worker_ready", "pid": os.getpid()})
        connection.send(
            {
                "kind": "objective_progress",
                "stage": "cold_owner_derivation",
                "ordinal": 1,
                "milestone": "stage_started",
            }
        )
        connection.send(
            {
                "kind": "objective_progress",
                "stage": "cold_owner_derivation",
                "ordinal": second_ordinal,
                "milestone": second_milestone,
            }
        )
        while True:
            pass

    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="fork",
        worker_target=invalid_sequence,
    )

    assert result["worker_error"]["code"] == "objective_progress_protocol_error"
    assert result["second_pass_started"] is False


def test_unknown_objective_marker_cannot_keep_worker_alive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    output = tmp_path / "confidence-ledger.json"
    output.write_bytes(checker.contract_bytes(contract))

    def marker_spam(
        *_args: object,
        objective_progress: Callable[[str], None],
        **_kwargs: object,
    ) -> object:
        for _ in range(4):
            objective_progress("unknown_keepalive_marker")
        return contract

    monkeypatch.setattr(checker, "build_live_contract", marker_spam)
    monkeypatch.setenv("JAX_PLATFORMS", "cpu")

    report = checker._run_one_process_closeout(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        output=output,
        cold=True,
        _process_start_method="fork",
    )

    assert report["status"] == "fail"
    assert report["second_pass_started"] is False
    assert any(
        issue["code"] == "objective_progress_protocol_error" for issue in report["issues"]
    ), report["issues"]


def test_warm_closeout_stage_plan_primes_cache_inside_spawn_worker() -> None:
    assert checker._closeout_stage_plan(cold=False) == (
        "warmup_owner_derivation",
        "warm_owner_derivation",
        "cache_hit_derivation",
    )


def test_normal_byte_stability_path_uses_killable_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _warm_bundle(monkeypatch)
    monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    payload = checker.contract_bytes(contract)
    calls: list[bool] = []
    start_methods: list[str] = []

    def monitored(
        *_args: object,
        cold: bool,
        process_start_method: str,
        **_kwargs: object,
    ) -> dict[str, object]:
        calls.append(cold)
        start_methods.append(process_start_method)
        return {
            "first_bytes": payload,
            "second_bytes": payload,
            "profiling_stop": False,
            "worker_error": None,
        }

    monkeypatch.setattr(checker, "_run_closeout_worker", monitored)
    monkeypatch.setattr(
        checker,
        "build_live_contract",
        lambda *_args, **_kwargs: pytest.fail("unmonitored build executed"),
    )

    derived, derived_bytes = checker._derive_byte_stable_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )

    assert calls == [True]
    assert start_methods == ["spawn"]
    assert derived == contract
    assert derived_bytes == payload


def test_monitored_derivation_names_missing_required_null_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = checker.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER
    contract = _projection_witness_contract(monkeypatch)
    payload = owner.artifact_projection(contract)
    _delete_path(
        payload,
        (
            "owner_bundle_projection",
            "n10",
            "routes",
            0,
            "row_addressable_variable",
        ),
    )
    checker._set_confidence_contract_identities(payload)
    invalid_bytes = json.dumps(payload, sort_keys=True).encode("utf-8")
    monkeypatch.setattr(
        checker,
        "_run_closeout_worker",
        lambda *_args, **_kwargs: {
            "first_bytes": invalid_bytes,
            "second_bytes": invalid_bytes,
            "profiling_stop": False,
            "worker_error": None,
        },
    )

    with pytest.raises(RuntimeError, match="schema_invalid") as exc_info:
        checker._derive_byte_stable_contract(
            POLICY_ENGINE_ROOT,
            catalog_path=CATALOG_PATH,
            l5_path=L5_PATH,
        )

    assert isinstance(exc_info.value.__cause__, checker.ValidationError)


def test_objectively_progressing_cold_worker_may_exceed_two_x_without_termination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _warm_bundle(monkeypatch)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    output = tmp_path / "confidence-ledger.json"
    output.write_bytes(checker.contract_bytes(contract))
    monkeypatch.setattr(checker, "_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    monkeypatch.setitem(
        checker._HISTORICAL_STAGE_SECONDS,
        "cold_owner_derivation",
        1.0,
    )
    monkeypatch.setitem(
        checker._HISTORICAL_STAGE_SECONDS,
        "cache_hit_derivation",
        1.0,
    )
    report_owner_progress = adapter._report_owner_progress

    def slow_real_owner_progress(milestone: str) -> None:
        report_owner_progress(milestone)
        time.sleep(0.05)

    monkeypatch.setattr(adapter, "_report_owner_progress", slow_real_owner_progress)
    monkeypatch.setattr(
        adapter,
        "_owner_consumed_input_set",
        lambda *_args, **_kwargs: contract.owner_bundle_projection.consumed_inputs,
    )
    stats = iter(
        (
            {"hits": 0, "misses": 1, "maxsize": 4, "currsize": 1},
            {"hits": 1, "misses": 1, "maxsize": 4, "currsize": 1},
            {"hits": 2, "misses": 1, "maxsize": 4, "currsize": 1},
        )
    )
    monkeypatch.setattr(checker, "owner_bundle_cache_stats", lambda: next(stats))
    monkeypatch.setenv("JAX_PLATFORMS", "cpu")

    report = checker._run_one_process_closeout(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        output=output,
        cold=True,
        _process_start_method="fork",
    )

    assert report["status"] == "pass", report["issues"]
    assert report["worker_terminated"] is False
    assert report["second_pass_started"] is True
    assert report["byte_stable_passes"] == 2
    assert report["first_derivation_wall_time_seconds"] > 0.4
    assert report["cold_closeout_budget_exceeded"] is True
    assert report["cold_closeout_budget_disposition"] == "completed_with_objective_progress"
    cold_comparison = next(
        row
        for row in report["historical_stage_comparison"]
        if row["stage"] == "cold_owner_derivation"
    )
    assert cold_comparison["within_two_x_historical"] is False


def test_closeout_writer_creates_missing_artifact_from_two_identical_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _warm_bundle(monkeypatch)
    contract = checker.build_live_contract(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )
    stats = iter(
        (
            {"hits": 0, "misses": 0, "maxsize": 4, "currsize": 0},
            {"hits": 0, "misses": 1, "maxsize": 4, "currsize": 1},
            {"hits": 1, "misses": 1, "maxsize": 4, "currsize": 1},
            {"hits": 2, "misses": 1, "maxsize": 4, "currsize": 1},
        )
    )
    monkeypatch.setattr(checker, "owner_bundle_cache_stats", lambda: next(stats))
    monkeypatch.setenv("JAX_PLATFORMS", "cpu")
    output = tmp_path / "new-confidence-ledger.json"

    report = checker._run_one_process_closeout(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        output=output,
        cold=False,
        write_output=True,
        _process_start_method="fork",
    )

    assert report["status"] == "pass", report["issues"]
    assert output.read_bytes() == checker.contract_bytes(contract)
    assert report["byte_stable_passes"] == 2


def _warm_bundle(monkeypatch: pytest.MonkeyPatch) -> adapter.OwnerEvidenceBundle:
    """Exercise accounting with recorded owners and a test-only file-based cache key.

    Both owner derivations below are doubles. A live source observation must
    reject those substitutions. The separate locked-host census test exercises
    that refusal and the actual source closure before any cache lookup.
    """
    from tools.quality.validation.layer3_gy_n13b_acquisition_contract import (
        N13bAcquisitionExecutorContract,
    )

    capstone = json.loads(
        (POLICY_ENGINE_ROOT / adapter.DEFAULT_N10_CAPSTONE).read_text(encoding="utf-8")
    )
    n13b = N13bAcquisitionExecutorContract.model_validate_json(
        (POLICY_ENGINE_ROOT / adapter.DEFAULT_N13B_CONTRACT).read_bytes()
    )

    def recorded_inputs(root: Path, *, catalog_path: Path, l5_path: Path) -> object:
        records = adapter._owner_cache_fence_records(
            root, catalog_path=catalog_path, l5_path=l5_path
        )
        return _sealed_owner_inputs(
            adapter._content_sha256(records),
            member_id="test-only:recorded-accounting-inputs",
            member_kind="artifact",
        )

    monkeypatch.setattr(adapter, "_owner_consumed_input_set", recorded_inputs)
    monkeypatch.setattr(adapter, "_recompute_n10_capstone", lambda _root: capstone)
    monkeypatch.setattr(
        adapter,
        "_recompute_n13b_contract",
        lambda _root, *, catalog_path, l5_path: n13b,
    )
    return adapter.load_owner_bundle(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
    )


_PROJECTION_WITNESS_CONTRACT: checker.FrozenConfidenceLedgerContract | None = None


def _projection_witness_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> checker.FrozenConfidenceLedgerContract:
    global _PROJECTION_WITNESS_CONTRACT
    if _PROJECTION_WITNESS_CONTRACT is None:
        bundle = _warm_bundle(monkeypatch)
        monkeypatch.setattr(checker, "load_owner_bundle", lambda *_args, **_kwargs: bundle)
        _PROJECTION_WITNESS_CONTRACT = checker.build_live_contract(
            POLICY_ENGINE_ROOT,
            catalog_path=CATALOG_PATH,
            l5_path=L5_PATH,
        )
    return _PROJECTION_WITNESS_CONTRACT


def _null_leaf_paths(
    value: object,
    path: tuple[str | int, ...] = (),
) -> Iterator[tuple[str | int, ...]]:
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _null_leaf_paths(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _null_leaf_paths(child, (*path, index))
    elif value is None:
        yield path


def _delete_path(payload: object, path: tuple[str | int, ...]) -> None:
    parent = payload
    for segment in path[:-1]:
        parent = parent[segment]  # type: ignore[index]
    del parent[path[-1]]  # type: ignore[index]


def _path_value(payload: object, path: tuple[str | int, ...]) -> object:
    value = payload
    for segment in path:
        value = value[segment]  # type: ignore[index]
    return value


class _ProjectionValue:
    def __init__(self, **values: object) -> None:
        self._values = values
        for name, value in values.items():
            setattr(self, name, value)

    def model_dump(self, *, mode: str) -> dict[str, object]:
        assert mode == "json"
        return dict(self._values)


def _fake_n13b_contract(
    *,
    authority_projection_sha256: str = "sha256:" + "1" * 64,
    outside_projection: str = "stable",
) -> SimpleNamespace:
    return SimpleNamespace(
        authority_owner=_ProjectionValue(
            projection_sha256=authority_projection_sha256,
            registry_entry_count=1,
        ),
        quarantine=_ProjectionValue(
            projection_sha256="sha256:" + "3" * 64,
            live_attempt_count=5,
            response_admitted_count=0,
            overlay_admitted_observation_count=0,
        ),
        world_growth=_ProjectionValue(
            projection_sha256="sha256:" + "4" * 64,
            admitted_observation_count=0,
            event_count=0,
        ),
        journal=SimpleNamespace(response_admitted_count=0),
        outside_projection=outside_projection,
    )


def _stub_n13b_recomputation(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored: SimpleNamespace,
    recomputed: SimpleNamespace,
) -> None:
    from tools.quality.validation import layer3_gy_n13b_acquisition_contract as n13b_owner

    contract_path = tmp_path / adapter.DEFAULT_N13B_CONTRACT
    contract_path.parent.mkdir(parents=True)
    contract_path.write_bytes(b"stored-n13b-contract")
    (tmp_path / adapter.DEFAULT_GENERATED_ARTIFACTS).write_bytes(
        (POLICY_ENGINE_ROOT / adapter.DEFAULT_GENERATED_ARTIFACTS).read_bytes()
    )
    (tmp_path / "catalog.duckdb").write_bytes(b"catalog")
    (tmp_path / "l5.json").write_bytes(b"l5")
    monkeypatch.setattr(
        n13b_owner.N13bAcquisitionExecutorContract,
        "model_validate_json",
        classmethod(lambda _cls, _payload: stored),
    )

    def derive(**kwargs: object) -> SimpleNamespace:
        assert kwargs["metadata_lineage_ordinal"] == 2
        return recomputed

    monkeypatch.setattr(n13b_owner, "derive_n13b_acquisition_executor_contract", derive)


def test_n11_owner_projection_retains_nested_runtime_failure_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The N11 wrapper preserves the runtime projection's typed cause and detail."""

    from polisyos.runtime.quality import confidence_ledger

    monkeypatch.setattr(adapter, "_owner_source_closure", lambda _root: ())
    monkeypatch.setattr(
        confidence_ledger,
        "_import_authority_closure_modules",
        lambda _closure: None,
    )

    def fail_projection(
        _repo_root: Path,
        _closure: tuple[tuple[str, str], ...],
        *,
        n5_recorded_optional_imports: object,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        assert n5_recorded_optional_imports is None
        raise confidence_ledger.ConfidenceLedgerError(
            "source_oracle_divergence",
            "selected provider identity did not match the live consumer",
        )

    monkeypatch.setattr(
        confidence_ledger,
        "_source_facade_runtime_projection",
        fail_projection,
    )
    with pytest.raises(adapter.OwnerProjectionError) as failure:
        adapter._owner_source_runtime_projection(POLICY_ENGINE_ROOT)

    assert failure.value.code == "owner_source_runtime_binding_mismatch"
    assert failure.value.detail == (
        "source_oracle_divergence: selected provider identity did not match the live consumer"
    )


def test_n11_owner_closure_uses_cold_first_party_optional_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N11 opts into cold optional closure candidates after a strict consumer refusal."""
    root = tmp_path
    tools = root / "tools"
    tools.mkdir()
    (tools / "__init__.py").write_text("", encoding="utf-8")
    consumer = "tools._e02_consumer"
    (tools / "_e02_consumer.py").write_text(
        "from ._e02_observability import get_metrics\n", encoding="utf-8"
    )
    (tools / "_e02_observability.py").write_text(
        "try:\n"
        "    from ._e02_metrics import get_metrics\n"
        "except ModuleNotFoundError:\n"
        "    def get_metrics(): return None\n",
        encoding="utf-8",
    )
    (tools / "_e02_metrics.py").write_text(
        "from ._e02_metrics_parts import get_metrics\n", encoding="utf-8"
    )
    (tools / "_e02_metrics_parts.py").write_text(
        "def get_metrics(): return None\n", encoding="utf-8"
    )
    monkeypatch.setattr(adapter, "_OWNER_SOURCE_ENTRY_MODULES", (consumer,))
    monkeypatch.setattr(adapter, "_declared_dynamic_producer_modules", lambda _root: ())

    assert consumer not in sys.modules
    assert "tools._e02_observability" not in sys.modules
    from polisyos.runtime.quality import confidence_ledger

    with pytest.raises(
        confidence_ledger.ConfidenceLedgerError,
        match="unsupported direct source binding: tools\\._e02_observability\\.get_metrics",
    ):
        confidence_ledger._resolve_authority_import_closure(root, consumer, include_tools=True)

    closure = adapter._owner_source_closure(root)
    assert consumer not in sys.modules
    assert "tools._e02_observability" not in sys.modules
    assert set(dict(closure)) == {
        "tools",
        consumer,
        "tools._e02_observability",
        "tools._e02_metrics",
        "tools._e02_metrics_parts",
    }


def test_n11_consumed_inputs_reconcile_complete_loaded_tools_closure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real N11 owner keeps the full census and rejects rebound code before cache."""

    from polisyos.runtime.quality import confidence_ledger

    assert _LOCKED_CAPTURED_HOST_AVAILABLE, "run this integration case in the locked early host"

    projection_function = adapter._owner_source_runtime_projection
    monitoring = sys.monitoring
    event = monitoring.events.PY_RETURN
    tool_id = next(
        (candidate for candidate in range(6) if monitoring.get_tool(candidate) is None), None
    )
    if tool_id is None:
        raise AssertionError("no free sys.monitoring tool ID for local result observation")
    witnessed: list[tuple[str, tuple[tuple[str, str], ...], dict[str, str]]] = []

    def observe_return(
        code: types.CodeType,
        _instruction_offset: int,
        value: object,
    ) -> None:
        if code is projection_function.__code__:
            witnessed.append(
                cast(
                    "tuple[str, tuple[tuple[str, str], ...], dict[str, str]]",
                    value,
                )
            )

    monitoring.use_tool_id(tool_id, "n11-owner-projection-test")
    try:
        monitoring.register_callback(tool_id, event, observe_return)
        monitoring.set_local_events(tool_id, projection_function.__code__, event)
        # Use the exact process settings that load_owner_bundle supplies.
        # The raw seal still has to reconcile every value against os.environ.
        declared = adapter._declared_owner_environment()
        previous = {name: os.environ.get(name) for name in declared}
        with adapter._temporary_owner_environment(declared):
            positive = adapter._owner_consumed_input_set(
                POLICY_ENGINE_ROOT,
                catalog_path=CATALOG_PATH,
                l5_path=L5_PATH,
            )
        assert {name: os.environ.get(name) for name in declared} == previous
        assert {
            member.member_id: member.resolved_identity
            for member in positive.members
            if member.member_kind == "environment"
        } == {
            name: adapter._content_sha256({"name": name, "value": value})
            for name, value in declared.items()
        }
    finally:
        try:
            monitoring.set_local_events(tool_id, projection_function.__code__, 0)
        finally:
            monitoring.free_tool_id(tool_id)

    assert len(witnessed) == 1
    runtime_projection_sha256, closure, source_hashes = witnessed[0]
    closure_by_name = dict(closure)
    assert closure_by_name["polisyos.fabric"] == "src/polisyos/fabric/__init__.py"
    assert "tools" in {name.partition(".")[0] for name, _path in closure}
    assert set(source_hashes) == set(closure_by_name)
    source_member_names = {
        member.member_id.removeprefix("module:")
        for member in positive.members
        if member.member_id.startswith("module:")
    }
    assert set(closure_by_name) == source_member_names
    for module_name, relative_path in closure:
        assert source_hashes[module_name] == adapter._file_sha256(
            POLICY_ENGINE_ROOT / relative_path
        )
    ledger_identity = confidence_ledger._policy_engine_deployment_identity(POLICY_ENGINE_ROOT)
    loader_binding = next(
        member
        for member in positive.members
        if member.member_id == "confidence-ledger-loaded-runtime"
    )
    expected_loader_identity = adapter._content_sha256(
        {
            "confidence_ledger_deployment_identity": ledger_identity,
            "owner_source_runtime_projection_sha256": runtime_projection_sha256,
        }
    )
    assert loader_binding.declared_identity == expected_loader_identity
    assert loader_binding.resolved_identity == expected_loader_identity

    module_name = "tools.quality.validation.check_layer3_gy_confidence_ledger"
    consumer = sys.modules[module_name]
    original_consumer = consumer.build_live_contract
    sibling_code = consumer.declared_outputs.__code__
    rebound = types.FunctionType(
        sibling_code,
        original_consumer.__globals__,
        name=original_consumer.__name__,
        argdefs=original_consumer.__defaults__,
        closure=original_consumer.__closure__,
    )
    rebound.__module__ = original_consumer.__module__
    rebound.__qualname__ = original_consumer.__qualname__
    rebound.__kwdefaults__ = original_consumer.__kwdefaults__
    rebound.__annotations__ = original_consumer.__annotations__
    monkeypatch.setattr(consumer, "build_live_contract", rebound)

    source_hashes_after_rebind = {
        relative_path: adapter._file_sha256(POLICY_ENGINE_ROOT / relative_path)
        for relative_path in closure_by_name.values()
    }
    assert source_hashes_after_rebind == {
        relative_path: source_hashes[module_name] for module_name, relative_path in closure
    }
    assert (
        confidence_ledger._policy_engine_deployment_identity(POLICY_ENGINE_ROOT) == ledger_identity
    )

    cache_before = adapter.owner_bundle_cache_stats()
    with pytest.raises(adapter.OwnerProjectionError) as exc_info:
        adapter.load_owner_bundle(
            POLICY_ENGINE_ROOT,
            catalog_path=CATALOG_PATH,
            l5_path=L5_PATH,
        )
    assert exc_info.value.code == "owner_source_runtime_code_mismatch"
    assert adapter.owner_bundle_cache_stats() == cache_before


def test_explicit_retained_scratch_contexts_survive_and_default_contexts_clean(
    tmp_path: Path,
) -> None:
    from tools.quality.validation import check_layer3_gy_depth_n_universality_contract as depth

    retained_root = checker._create_retained_scratch_root(tmp_path / "retained")
    assert retained_root == (tmp_path / "retained").resolve()

    with checker._retained_tempdir(
        prefix="n11-accounted-",
        retained_scratch_root=retained_root,
    ) as n11_path:
        n11_retained = Path(n11_path)
        (n11_retained / "marker").write_text("n11", encoding="utf-8")
    assert (n11_retained / "marker").read_text(encoding="utf-8") == "n11"

    with depth._n10_replay_tempdir(
        prefix="n10-role-replay-",
        retained_scratch_root=retained_root,
    ) as n10_path:
        n10_retained = Path(n10_path)
        (n10_retained / "marker").write_text("n10", encoding="utf-8")
    assert (n10_retained / "marker").read_text(encoding="utf-8") == "n10"

    with checker._retained_tempdir(
        prefix="n11-default-",
        retained_scratch_root=None,
    ) as default_path:
        default_directory = Path(default_path)
        assert default_directory.is_dir()
    assert not default_directory.exists()

    with pytest.raises(ValueError, match="retained_scratch_root_must_be_absolute"):
        checker._create_retained_scratch_root(Path("relative-scratch"))
    with pytest.raises(FileExistsError, match="retained_scratch_root_must_be_new"):
        checker._create_retained_scratch_root(retained_root)


def test_n10_retained_scratch_root_is_admitted_before_directory_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.quality.validation import check_layer3_gy_depth_n_universality_contract as depth
    from tools.quality.validation.substrate_source_context import (
        CandidateSubstrateSourceContext,
        CandidateSubstrateSourceError,
    )

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside_root = tmp_path / "outside-retained"
    outside_root.mkdir()
    source_context = CandidateSubstrateSourceContext(
        code_root=POLICY_ENGINE_ROOT.resolve(),
        source_owner_root=POLICY_ENGINE_ROOT.resolve(),
        workspace_root=workspace.resolve(),
        manifest_ref="test-only-workspace-context",
        manifest_sha256="0" * 64,
    )
    allocations: list[dict[str, object]] = []

    def record_temporary_directory(**kwargs: object) -> object:
        allocations.append(kwargs)
        raise AssertionError("rejected retained root reached temporary directory creation")

    with monkeypatch.context() as patch:
        patch.setattr(depth, "TemporaryDirectory", record_temporary_directory)
        with pytest.raises(
            CandidateSubstrateSourceError,
            match="selected_substrate_workspace_output_escape",
        ):
            depth._n10_replay_tempdir(
                prefix="n10-outside-retained-",
                retained_scratch_root=outside_root,
                source_context=source_context,
            )
    assert allocations == []
    assert list(outside_root.iterdir()) == []

    retained_root = workspace / "retained"
    retained_root.mkdir()
    with depth._n10_replay_tempdir(
        prefix="n10-internal-retained-",
        retained_scratch_root=retained_root,
        source_context=source_context,
    ) as retained_path:
        retained_directory = Path(retained_path).resolve()
        assert retained_directory.is_relative_to(retained_root.resolve())
        assert retained_directory.is_relative_to(workspace.resolve())
        assert source_context.require_workspace_tree(retained_directory) == retained_directory
        marker = retained_directory / "retained-marker"
        marker.write_text("kept", encoding="utf-8")
    assert marker.read_text(encoding="utf-8") == "kept"

    with depth._n10_replay_tempdir(
        prefix="n10-default-context-",
        retained_scratch_root=None,
        source_context=source_context,
        default_parent=workspace,
    ) as default_path:
        default_directory = Path(default_path)
        assert default_directory.is_dir()
        assert default_directory.parent == workspace.resolve()
    assert not default_directory.exists()


def test_cached_n10_replay_passes_retained_root_to_every_role(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from tools.quality.validation import check_layer3_gy_depth_n_universality_contract as depth

    roles = tuple(depth.PLAIN_LANGUAGE_PROOF_REQUESTS)
    observed: list[tuple[str, Path | None]] = []

    async def record_replay_root(
        _repo_root: Path,
        *,
        role: str,
        recording: object,
        historical_domain_run: object = None,
        source_context: object = None,
        retained_scratch_root: Path | None = None,
    ) -> tuple[dict[str, object], dict[str, object], tuple[object, ...]]:
        del recording, historical_domain_run, source_context
        observed.append((role, retained_scratch_root))
        return {"terminal_distribution": {}}, {"role": role}, (object(),)

    monkeypatch.setattr(depth, "_build_pending_payload", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(depth, "_domain_run_and_normalized_recording", record_replay_root)
    monkeypatch.setattr(
        depth,
        "_controlled_recording_receipt_blocks",
        lambda *_args, **_kwargs: (),
    )
    monkeypatch.setattr(depth, "_depth_summary_comparison_admissions", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(
        depth,
        "build_gy_comparison_projection_plan",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(depth, "_set_artifact_identities", lambda *_args, **_kwargs: None)

    retained_root = tmp_path.resolve()
    asyncio.run(
        depth._complete_payload_from_recordings(
            POLICY_ENGINE_ROOT,
            recordings={role: {} for role in roles},
            retained_scratch_root=retained_root,
        )
    )

    assert observed == [(role, retained_root) for role in roles]


def test_retained_root_is_bound_to_owner_bundle_cache_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _sealed_owner_inputs("sha256:" + "1" * 64)
    observed_roots: list[str | None] = []
    bundle = SimpleNamespace(consumed_inputs=inputs)

    monkeypatch.setattr(
        adapter,
        "_owner_consumed_input_set",
        lambda *_args, **_kwargs: inputs,
    )

    def cached_owner(
        _repo_root: str,
        _catalog_path: str,
        _l5_path: str,
        _input_key: str,
        retained_scratch_root: str | None = None,
    ) -> object:
        observed_roots.append(retained_scratch_root)
        return bundle

    monkeypatch.setattr(adapter, "_load_owner_bundle_cached", cached_owner)
    first_root = checker._create_retained_scratch_root(tmp_path / "first-retained")
    second_root = checker._create_retained_scratch_root(tmp_path / "second-retained")

    for retained_root in (first_root, first_root, second_root):
        adapter.load_owner_bundle(
            POLICY_ENGINE_ROOT,
            catalog_path=CATALOG_PATH,
            l5_path=L5_PATH,
            retained_scratch_root=retained_root,
        )

    assert observed_roots == [
        first_root.as_posix(),
        first_root.as_posix(),
        second_root.as_posix(),
    ]


def test_recorded_legacy_cache_projection_remains_byte_readable_without_authority() -> None:
    """Read the actual tracked legacy record, never reissue it as a cache/authority."""
    from polisyos.runtime.quality.authority import (
        AuthorityEnvelopeError,
        SealedConsumedInputSet,
        assert_consumed_input_reuse,
    )

    path = (
        POLICY_ENGINE_ROOT
        / "architecture/policy_design_case/layer3_gy_confidence_ledger_contract.json"
    )
    original = path.read_bytes()
    parsed = checker._parse_contract_bytes(original)
    snapshot = parsed.owner_bundle_projection.consumed_inputs
    assert type(snapshot) is SealedConsumedInputSet
    assert checker.contract_bytes(parsed) == original
    with pytest.raises(AuthorityEnvelopeError, match="legacy_not_authoritative"):
        assert_consumed_input_reuse(
            snapshot,
            closure=snapshot.same_input_closure,
            fresh_members=snapshot.members,
        )


@pytest.mark.parametrize("version", ["unknown", None])
def test_recorded_cache_projection_never_falls_back_from_an_unknown_new_version(
    version: object,
) -> None:
    path = (
        POLICY_ENGINE_ROOT
        / "architecture/policy_design_case/layer3_gy_confidence_ledger_contract.json"
    )
    payload = json.loads(path.read_bytes())
    payload["owner_bundle_projection"]["consumed_inputs"]["schema_version"] = version
    with pytest.raises(RuntimeError, match="schema_invalid"):
        checker._parse_contract_bytes(json.dumps(payload).encode())


def test_new_declared_cache_projection_has_an_explicit_versioned_reader() -> None:
    from polisyos.runtime.quality.authority import DeclaredBasisCacheSeal

    path = (
        POLICY_ENGINE_ROOT
        / "architecture/policy_design_case/layer3_gy_confidence_ledger_contract.json"
    )
    payload = json.loads(path.read_bytes())["owner_bundle_projection"]
    payload["consumed_inputs"] = _sealed_owner_inputs("sha256:" + "1" * 64).model_dump(mode="json")
    parsed = checker.OwnerBundleProjection.model_validate(payload)
    assert type(parsed.consumed_inputs) is DeclaredBasisCacheSeal
    assert parsed.consumed_inputs.authority_role == "diagnostic_only"
    assert parsed.consumed_inputs.purpose_completeness_basis == "not_established"


@pytest.mark.skipif(
    not _LOCKED_CAPTURED_HOST_AVAILABLE,
    reason="requires tools/authority with the locked-wheel-providers profile",
)
def test_n11_authority_worker_captures_and_reuses_locked_provider_across_two_passes() -> None:
    """The direct Authority child consumes the same selected provider in both passes."""

    result = checker._run_closeout_worker(
        POLICY_ENGINE_ROOT,
        catalog_path=CATALOG_PATH,
        l5_path=L5_PATH,
        cold=True,
        process_start_method="spawn",
        authority_worker=True,
        authority_scenario="binding_probe",
    )

    assert result["worker_error"] is None, result["worker_error"]
    assert result["process_group_clean"] is True
    assert result["worker_pid"] == result["verified_pgid"]
    assert result["bootstrap_verified"] is True
    assert result["second_pass_started"] is True, result["worker_profile"]
    capture_message = result["authority_capture_message"]
    receipt = result["authority_capture_receipt"]
    assert type(capture_message) is dict
    assert type(receipt) is dict
    assert capture_message["pid"] == result["worker_pid"]
    assert capture_message["parent_pid"] == os.getpid()
    assert capture_message["pgid"] == result["worker_pid"]
    assert capture_message["sid"] == result["worker_pid"]
    assert capture_message["capture_phase"] == "collecting"
    assert receipt["status"] == "observed_candidate"
    assert receipt["authority"] is False
    assert receipt["phase"] == "closed"
    assert receipt["pid"] == result["worker_pid"]
    assert receipt["parent_pid"] == os.getpid()
    assert receipt["source_frame"]["head"] == capture_message["source_head"]
    assert receipt["source_frame"]["tree"] == capture_message["source_tree"]
    assert receipt["lock_sha256"] == capture_message["lock_sha256"]
    assert receipt["target_source_sha256"] == capture_message["target_source_sha256"]
    assert {row[0] for row in receipt["locked_python_members"]} == {
        "sklearn.linear_model",
        "sklearn.linear_model._base",
        "sklearn.linear_model._logistic",
    }
    assert {row[0] for row in receipt["locked_native_members"]} == {"numpy._core._multiarray_umath"}
    assert result["first_bytes"] == result["second_bytes"]
    first = json.loads(result["first_bytes"])
    second = json.loads(result["second_bytes"])
    assert first == second
    assert first["optional_import_event"] == {
        "importer": "polisyos.foundry.methods.catalog.causal._sklearn_compat",
        "provider": "sklearn.linear_model",
        "requested_exports": ["LinearRegression", "LogisticRegression"],
    }
    assert first["locked_python_members"] == receipt["locked_python_members"]
    assert [first["locked_native_member"]] == receipt["locked_native_members"]
    compat = "polisyos.foundry.methods.catalog.causal._sklearn_compat"
    wrapper = "polisyos.foundry.methods.catalog.causal.nuisance_backends"
    expected_routes = []
    for name in (compat, wrapper):
        relative = f"src/{name.replace('.', '/')}.py"
        source_sha256 = hashlib.sha256((POLICY_ENGINE_ROOT / relative).read_bytes()).hexdigest()
        expected_routes.append([name, relative, source_sha256])
    assert first["selected_source_routes"] == expected_routes
    optional_import_rows = first["locked_optional_import_rows"]
    assert first["locked_optional_import_rows_sha256"] == adapter._content_sha256(
        tuple(optional_import_rows)
    )
    assert len(optional_import_rows) == 3
    assert len({row["edge"][1] for row in optional_import_rows}) == 1
    for row in optional_import_rows:
        edge, proof = row["edge"], row["proof"]
        assert edge[0] == wrapper
        assert edge[2] == expected_routes[1][2]
        assert edge[3] == compat
        assert edge[4] == edge[5]
        assert proof["consumer_import"] == edge
        assert proof["wrapper_source_sha256"] == expected_routes[0][2]
    optional_imports_by_name = {row["edge"][4]: row["proof"] for row in optional_import_rows}
    assert set(optional_imports_by_name) == {
        "SKLEARN_AVAILABLE",
        "LinearRegression",
        "LogisticRegression",
    }
    assert {
        row[0] for row in optional_imports_by_name["SKLEARN_AVAILABLE"]["locked_class_imports"]
    } == {"LinearRegression", "LogisticRegression", "SVC"}
    assert first["propensity_backend"] == "logistic"
    probabilities = first["propensity_probabilities"]
    assert abs(first["outcome_line_prediction_at_4"] - 14.0) <= 1e-12
    assert len(probabilities) == 6
    assert all(0.0 < value < 1.0 for value in probabilities)
    assert all(left < right for left, right in pairwise(probabilities))
    assert receipt["worker_terminal"] == {
        "kind": "worker_complete",
        "pid": result["worker_pid"],
        "stage_results": [
            {
                "stage": "binding_probe_first",
                "result_role": "first",
                "contract_sha256": checker.hashlib.sha256(result["first_bytes"]).hexdigest(),
            },
            {
                "stage": "binding_probe_second",
                "result_role": "second",
                "contract_sha256": checker.hashlib.sha256(result["second_bytes"]).hexdigest(),
            },
        ],
    }


@pytest.mark.skipif(
    not _LOCKED_CAPTURED_HOST_AVAILABLE,
    reason="requires tools/authority with the locked-wheel-providers profile",
)
def test_n11_authority_worker_refuses_a_missing_selected_wheel_before_target_import(
    tmp_path: Path,
) -> None:
    """A missing nested wheel selector yields no worker protocol or target import."""

    host = sys.__dict__["_polisyos_loaded_host_v1"]
    snapshot = host["n11_worker_source_snapshot"]
    with pytest.raises(TypeError):
        snapshot["source_frame"]["head"] = "0" * 40
    invalid_wheel_path = tmp_path / "wheel-directory-is-a-file"
    invalid_wheel_path.write_bytes(b"not a wheel directory")
    parent, child = checker.multiprocessing.get_context("spawn").Pipe(duplex=True)
    try:
        with pytest.raises(RuntimeError, match="n11_worker_capture_refused"):
            host["launch_n11_worker"](
                host,
                worker_channel_fd=child.fileno(),
                worker_kwargs={
                    "authority_scenario": "missing_wheel_refusal_probe",
                    "_missing_wheel_directory": invalid_wheel_path.as_posix(),
                },
            )
    finally:
        child.close()
    try:
        assert parent.poll(2.0)
        with pytest.raises(EOFError):
            parent.recv()
    finally:
        parent.close()


@pytest.mark.skipif(
    not _LOCKED_CAPTURED_HOST_AVAILABLE,
    reason="requires tools/authority with the locked-wheel-providers profile",
)
@pytest.mark.parametrize(
    ("authority_scenario", "expected_detail"),
    [
        ("binding_probe_remove_after_first", "n11_worker_provider_endpoint_not_current"),
        (
            "binding_probe_remove_optional_event_after_first",
            "n11_worker_optional_initializer_event_not_established",
        ),
    ],
)
def test_n11_authority_worker_removal_blocks_terminal_and_preserves_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authority_scenario: str,
    expected_detail: str,
) -> None:
    """Removing selected evidence before pass two prevents terminal receipt and write."""

    contract = checker._read_contract(POLICY_ENGINE_ROOT / checker.OUTPUT_PATH)
    catalog_path = tmp_path / "probe-catalog.bin"
    catalog_path.write_bytes(b"N11 captured worker probe catalog input\n")
    l5_path = tmp_path / "probe-l5.json"
    l5_path.write_bytes(b"{}\n")
    output = tmp_path / "confidence-ledger.json"
    previous_bytes = b"previous-governed-bytes\n"
    output.write_bytes(previous_bytes)
    monkeypatch.setattr(checker, "_parse_contract_bytes", lambda _payload: contract)
    monkeypatch.setattr(
        checker,
        "validate_payload",
        lambda *_args, **_kwargs: {"issues": []},
    )
    monkeypatch.setattr(
        checker,
        "corrupt_field_drift_check",
        lambda _contract: {"issues": []},
    )

    report = checker._run_one_process_closeout(
        POLICY_ENGINE_ROOT,
        catalog_path=catalog_path,
        l5_path=l5_path,
        output=output,
        cold=True,
        write_output=True,
        authority_worker=True,
        authority_scenario=authority_scenario,
    )

    assert report["status"] == "fail"
    worker_issue = next(
        issue for issue in report["issues"] if issue["code"] == "closeout_worker_error"
    )
    assert worker_issue["detail"] == expected_detail
    assert report["second_pass_started"] is True
    assert report["authority_capture_receipt"] is None
    assert report["process_group_clean"] is True
    assert output.read_bytes() == previous_bytes


def test_confidence_ledger_authority_entry_refuses_missing_locked_wheel_profile() -> None:
    """A protected checker entry cannot fall through to an unqualified host."""

    from tools import authority_bootstrap

    with pytest.raises(SystemExit, match="confidence_ledger_requires_locked_wheel_profile"):
        authority_bootstrap.main(["confidence-ledger", "--check"])


def test_confidence_ledger_authority_entry_dispatches_with_explicit_locked_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The finite outer entry passes checker argv and retained wheel selection."""

    from tools import authority_bootstrap

    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        authority_bootstrap,
        "_launch",
        lambda mode, args, **kwargs: calls.append((mode, args, kwargs)) or 0,
    )

    assert (
        authority_bootstrap.main(
            [
                "--wheel-dir",
                str(tmp_path),
                "--native-profile",
                "locked-wheel-providers",
                "confidence-ledger",
                "--check",
            ]
        )
        == 0
    )
    assert calls == [
        (
            "confidence-ledger",
            ["--check"],
            {"wheel_directory": tmp_path, "native_profile": "locked_wheel_providers"},
        )
    ]


@pytest.mark.parametrize(
    ("case", "refusal", "io_counts"),
    [
        ("large-local", None, (1, 1, 1)),
        ("small-local", None, (1, 0, 1)),
        ("wrong-length", "provider_wheel_size_mismatch", (1, 0, 0)),
        ("wrong-digest", "provider_wheel_digest_mismatch", (1, 1, 0)),
        ("changed-member", "provider_installed_source_mismatch", (1, 1, 1)),
        ("over-local-cap", "provider_locked_wheel_unavailable", (0, 0, 0)),
        ("over-local-budget", "provider_wheel_budget_unavailable", (0, 0, 0)),
        ("over-network-budget", "provider_wheel_budget_unavailable", (0, 0, 0)),
        ("network-profile", "provider_locked_wheel_unavailable", (0, 0, 0)),
        ("native-profile", "provider_locked_wheel_unavailable", (0, 0, 0)),
    ],
)
def test_authority_large_wheel_uses_only_verified_local_python_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    refusal: str | None,
    io_counts: tuple[int, int, int],
) -> None:
    """Check locked local selection, digest custody and resource lifetime."""
    from tools import authority_bootstrap

    name = "capture_provider"
    payloads = {f"{name}.py": b"answer = 42\n", f"{name}.so": b"native selector fixture"}
    info_name = f"{name}-1.0.dist-info"
    metadata = {
        "METADATA": b"Metadata-Version: 2.1\nName: capture-provider\nVersion: 1.0\n",
        "WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    site = tmp_path / "site"
    info = site / info_name
    info.mkdir(parents=True)
    for label, data in metadata.items():
        (info / label).write_bytes(data)
    for member, data in payloads.items():
        (site / member).write_bytes(data)
    (info / "RECORD").write_text("".join(f"{member},,\n" for member in payloads), encoding="utf-8")
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    archive = wheel_dir / f"{name}-1.0-py3-none-any.whl"
    with zipfile.ZipFile(archive, "w") as wheel:
        for label, data in metadata.items():
            wheel.writestr(f"{info_name}/{label}", data)
        for member, data in payloads.items():
            wheel.writestr(member, data)
    source = site / f"{name}.py"
    if case == "changed-member":
        source.write_bytes(b"answer = 41\n")
    payload = archive.read_bytes()
    archive_hash = f"sha256:{hashlib.sha256(payload).hexdigest()}"
    declared_size = len(payload) + 1 if case == "wrong-length" else len(payload)
    declared_hash = f"sha256:{'0' * 64}" if case == "wrong-digest" else archive_hash
    lock = f"""
[[package]]
name = "capture-provider"
version = "1.0"
wheels = [
    {{ url = "https://fixtures.invalid/{archive.name}", hash = "{declared_hash}", size = {declared_size} }},
]
""".encode()
    small_limit = (
        len(payload) if case in {"small-local", "over-network-budget"} else len(payload) - 1
    )
    local_limit = declared_size - 1 if case == "over-local-cap" else declared_size
    local_budget = declared_size - 1 if case == "over-local-budget" else declared_size
    network_budget = declared_size if case == "over-local-budget" else declared_size - 1
    monkeypatch.setattr(authority_bootstrap, "_MAX_PROVIDER_WHEEL_BYTES", small_limit)
    monkeypatch.setattr(authority_bootstrap, "_MAX_LOCAL_PYTHON_WHEEL_BYTES", local_limit)
    monkeypatch.setattr(authority_bootstrap, "_MAX_LOCAL_PROVIDER_TOTAL_BYTES", local_budget)
    monkeypatch.setattr(authority_bootstrap, "_MAX_PROVIDER_TOTAL_BYTES", network_budget)
    monkeypatch.setattr(authority_bootstrap, "_WHEEL_STREAM_CHUNK_BYTES", 17)

    opened: list[int] = []
    snapshots = []
    inspected = []
    open_file = os.open
    temporary_file = authority_bootstrap.tempfile.TemporaryFile
    open_zip = zipfile.ZipFile

    def checked_open(path, flags, *args, **kwargs):
        fd = open_file(path, flags, *args, **kwargs)
        if path == archive:
            assert flags & os.O_NOFOLLOW
            opened.append(fd)
        return fd

    def checked_snapshot(*args, **kwargs):
        snapshot = temporary_file(*args, **kwargs)
        snapshots.append(snapshot)
        return snapshot

    def checked_zip(verified, *args, **kwargs):
        inspected.append(verified)
        return open_zip(verified, *args, **kwargs)

    def refuse_network(*_args, **_kwargs):
        pytest.fail("large network wheel reached download")

    monkeypatch.setattr(authority_bootstrap.os, "open", checked_open)
    monkeypatch.setattr(authority_bootstrap.tempfile, "TemporaryFile", checked_snapshot)
    monkeypatch.setattr(authority_bootstrap.zipfile, "ZipFile", checked_zip)
    monkeypatch.setattr(
        authority_bootstrap._LockedWheelSourceSelector, "_archive_bytes", refuse_network
    )
    network_profile = case in {"network-profile", "over-network-budget"}
    selector = authority_bootstrap._LockedWheelSourceSelector(
        tmp_path, site, lock, wheel_directory=None if network_profile else wheel_dir
    )
    result = (
        selector.select_native(name, str(site / f"{name}.so"))
        if case == "native-profile"
        else selector.select(name, str(source))
    )
    if refusal is None:
        member_digest = hashlib.sha256(payloads[source.name]).hexdigest()
        relative = source.relative_to(tmp_path).as_posix()
        assert result == (relative, member_digest)
        assert selector._selected[name] == (relative, member_digest, archive_hash)
        assert selector.select(name, str(source), _retained_only=True) == result
        assert selector._remaining_bytes == 0
    else:
        assert result is None
        assert selector._refused[name] == refusal
    assert selector._native_wheel_archives == {}
    assert (len(opened), len(snapshots), len(inspected)) == io_counts
    if snapshots and inspected:
        assert inspected[0] is snapshots[0]
    assert all(snapshot.closed for snapshot in snapshots)
    for descriptor in opened:
        with pytest.raises(OSError):
            os.fstat(descriptor)


def test_authority_worker_exit_observation_keeps_the_process_group_id_owned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Popen adapter observes exit without reaping before group cleanup."""

    process = checker.subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", "-c", "pass"],
        start_new_session=True,
    )
    adapted = checker._SubprocessWorkerProcess(process)
    adapted.join(timeout=10.0)

    assert adapted.exitcode == 0
    observed = os.waitid(
        os.P_PID,
        adapted.pid,
        os.WEXITED | os.WNOHANG | os.WNOWAIT,
    )
    assert observed is not None and observed.si_pid == adapted.pid
    assert checker._stop_worker(adapted, verified_pgid=adapted.pid) is True
    assert process.returncode == 0
    signal_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        checker.os,
        "killpg",
        lambda pgid, signum: signal_calls.append((pgid, signum)),
    )
    assert checker._stop_worker(adapted, verified_pgid=adapted.pid) is True
    assert signal_calls == []
