"""Behavioral comparison controls built from an actual public Foundry source."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

import pytest
from unit.scientist.nodes.builtins.decide.test_policy_runtime_method_metrics import (
    _exercise_public_execute_method_metric_source,
)

from polisyos.core.artifacts import validate_core_model_json_artifact
from polisyos.core.artifacts.manifest import artifact_ref_identity_key
from polisyos.core.contracts.foundry import MethodExecutionBundle
from polisyos.scientist.nodes.builtins.decide import policy_runtime_method_metrics as metrics

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def comparison_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Keep the real captured environment and selected plan; execute no replacement."""
    source = _exercise_public_execute_method_metric_source(
        tmp_path, monkeypatch, canonical_compile=True
    )
    store = source["store"]
    bundle = validate_core_model_json_artifact(MethodExecutionBundle, store, source["bundle_ref"])
    ref = bundle.environment_manifest_ref
    assert ref is not None
    import json

    return {
        **source,
        "raw": json.loads(store.get_bytes(ref)),
        "manifest": store.get_manifest(ref),
        "plan_ref": bundle.exec_plan_ref,
    }


def test_actual_environment_reconciles_plan_without_erasing_semantics(
    comparison_source: dict[str, Any],
) -> None:
    """A captured producer source is projected without changing its persisted bytes."""
    source = comparison_source
    raw = source["raw"]
    original = deepcopy(raw)
    projected = metrics._ex_ante_comparison_environment(
        raw, manifest=source["manifest"], plan_ref=source["plan_ref"]
    )
    assert raw == original
    assert raw["custom_metadata"]["exec_plan_id"] == str(source["plan_ref"].artifact_id)
    assert projected == {
        **{key: value for key, value in original.items() if key != "captured_at"},
        "custom_metadata": {
            key: value
            for key, value in original["custom_metadata"].items()
            if key != "exec_plan_id"
        },
    }


@pytest.mark.parametrize(
    "mutation",
    [
        "wrong_id",
        "missing_id",
        "malformed_id",
        "profile",
        "missing_edge",
        "unknown_top_level",
        "unknown",
    ],
)
def test_ranking_refuses_environment_with_unreconciled_plan_or_unknown_metadata(
    comparison_source: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    """The actual ranking path must consume reconciliation, not just carry its markers."""
    source = comparison_source
    original = metrics._ex_ante_comparison_environment

    def corrupt(raw: Any, *, manifest: Any, plan_ref: Any) -> dict[str, Any]:
        changed = deepcopy(raw)
        if mutation == "wrong_id":
            changed["custom_metadata"]["exec_plan_id"] = "sha256:" + "f" * 64
        elif mutation == "missing_id":
            del changed["custom_metadata"]["exec_plan_id"]
        elif mutation == "malformed_id":
            changed["custom_metadata"]["exec_plan_id"] = [str(plan_ref.artifact_id)]
        elif mutation == "profile":
            plan_ref = plan_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "f" * 64})
        elif mutation == "missing_edge":
            manifest = manifest.model_copy(
                update={"inputs": [edge for edge in manifest.inputs if edge.role != "exec_plan"]}
            )
        elif mutation == "unknown_top_level":
            changed["unregistered_environment_switch"] = True
        else:
            changed["custom_metadata"]["unknown_semantic_switch"] = True
        return original(changed, manifest=manifest, plan_ref=plan_ref)

    monkeypatch.setattr(metrics, "_ex_ante_comparison_environment", corrupt)
    result = metrics.recompute_completed_ex_ante_rank_projection(
        source["store"], basis=source["projection"].basis, candidate_ref=source["candidate_ref"]
    )
    assert result.status != "selected"
    assert result.comparison_contract_sha256 is None
    assert result.maximizing_coordinate is None


@pytest.mark.parametrize("field", ["seed", "loaded_method_identities", "backend"])
def test_ranking_comparison_retains_actual_environment_semantic_fields(
    comparison_source: dict[str, Any], monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    """Same numerical result with a changed semantic environment cannot compare equal."""
    source = comparison_source
    before = metrics.recompute_completed_ex_ante_rank_projection(
        source["store"], basis=source["projection"].basis, candidate_ref=source["candidate_ref"]
    )
    original = metrics._ex_ante_comparison_environment

    def drift(raw: Any, *, manifest: Any, plan_ref: Any) -> dict[str, Any]:
        changed = deepcopy(raw)
        if field == "backend":
            changed["jax"]["default_backend"] = "different_actual_backend"
        elif field == "seed":
            changed["custom_metadata"][field] += 1
        else:
            changed["custom_metadata"][field] = [
                *changed["custom_metadata"][field],
                {"additional_actual_method": True},
            ]
        return original(changed, manifest=manifest, plan_ref=plan_ref)

    monkeypatch.setattr(metrics, "_ex_ante_comparison_environment", drift)
    after = metrics.recompute_completed_ex_ante_rank_projection(
        source["store"], basis=source["projection"].basis, candidate_ref=source["candidate_ref"]
    )
    assert before.status == after.status == "selected"
    assert before.maximizing_coordinate == after.maximizing_coordinate
    assert before.comparison_contract_sha256 != after.comparison_contract_sha256


def test_restricted_call_reconciles_actual_numpy_with_the_selected_snapshot(
    comparison_source: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Resolve one actual graph, then challenge its readback under the same profile."""
    import numpy as np

    source = comparison_source
    store = source["store"]
    ref = source["bundle_ref"]
    bundle = validate_core_model_json_artifact(MethodExecutionBundle, store, ref)
    assert "environment_manifest_captured_before_method_dispatch" in bundle.limitations
    assert "environment_fingerprint_excludes_loaded_method_identity" in bundle.limitations
    assert bundle.environment_manifest_ref is not None
    assert source["raw"]["dependencies"]["key_packages"]["numpy"] == np.__version__

    def read():
        calls = []
        result = metrics.recompute_completed_ex_ante_rank_projection(
            store,
            basis=source["projection"].basis,
            candidate_ref=source["candidate_ref"],
            restricted_exante_call_collector=calls,
        )
        return result, calls

    before, calls = read()
    assert before.status == "selected", before.limitations
    (call,) = calls
    assert call.occurrence in bundle.occurrences
    assert call.witness.status == "verified"
    assert call.witness.backend_runtime_fingerprint
    assert call.witness.input_capture_ref is not None
    assert artifact_ref_identity_key(call.witness.input_capture_ref) == artifact_ref_identity_key(
        call.input_capture_ref
    )
    assert call.witness.method_callable_sha256 and call.witness.profile_revision_sha256
    assert MethodExecutionBundle.model_validate_json(bundle.model_dump_json()) == bundle

    with monkeypatch.context() as patch:
        patch.setattr(np, "__version__", "0.0.0+substitution")
        drift, rows = read()
        assert drift.status == "verification_missing", drift
        assert drift.limitations == ("restricted_exante_numpy_version_not_established",)
        assert not rows
    replay, rows = read()
    assert replay == before
    assert rows[0].witness == call.witness

    digest = str(bundle.environment_manifest_ref.artifact_id).removeprefix("sha256:")
    (blob,) = (tmp_path / "cas").rglob(f"{digest}.blob")
    saved = blob.with_suffix(".withheld")
    blob.rename(saved)
    try:
        missing, rows = read()
        assert missing.status in ("invalid", "verification_missing")
        assert not rows
    finally:
        saved.rename(blob)
    assert read()[0] == before


def test_restricted_replay_refuses_stale_pre_dispatch_numpy_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persist a valid manifest whose observed version disagrees with the real dispatch."""
    from polisyos.core.artifacts import _env_capture

    original = _env_capture.safe_package_version
    with monkeypatch.context() as patch:
        patch.setattr(
            _env_capture,
            "safe_package_version",
            lambda name: "0.0.0+stale" if name == "numpy" else original(name),
        )
        source = _exercise_public_execute_method_metric_source(
            tmp_path, monkeypatch, canonical_compile=True
        )
    store = source["store"]
    bundle = validate_core_model_json_artifact(MethodExecutionBundle, store, source["bundle_ref"])
    assert bundle.environment_manifest_ref is not None
    import json

    snapshot = json.loads(store.get_bytes(bundle.environment_manifest_ref))
    assert snapshot["dependencies"]["key_packages"]["numpy"] == "0.0.0+stale"
    calls = []
    replay = metrics.recompute_completed_ex_ante_rank_projection(
        store,
        basis=source["projection"].basis,
        candidate_ref=source["candidate_ref"],
        restricted_exante_call_collector=calls,
    )
    assert replay.status == "verification_missing", replay
    assert replay.limitations == ("restricted_exante_numpy_version_not_established",)
    assert not calls
