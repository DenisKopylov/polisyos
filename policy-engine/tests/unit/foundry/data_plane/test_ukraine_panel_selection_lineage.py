from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from polisyos.core.artifacts import (
    FileSystemCAS,
    InputRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.foundry.data_plane import (
    load_selected_ukraine_panel_input,
    load_ukraine_foundry_intake,
)
from tests._helpers.ukraine_foundry_intake import _ukraine_intake_manifests


def _produce_intake(tmp_path: Path):
    store = FileSystemCAS(tmp_path / "cas")
    intake = load_ukraine_foundry_intake(
        store,
        stage_manifests=_ukraine_intake_manifests(tmp_path),
        allowed_root=tmp_path,
    )
    return store, intake


def test_real_intake_producer_panel_transport_reopens_typed_d2_input(tmp_path: Path) -> None:
    store, intake = _produce_intake(tmp_path)
    selected_ref = intake.method_contract_refs["d2_panel_observational"]
    assert all(
        ref.manifest_profile_sha256 is not None
        for ref in (selected_ref, intake.method_input_bundle_ref, intake.receipt_ref)
    )
    assert all(
        edge.manifest_profile_sha256 is not None
        for ref in (selected_ref, intake.method_input_bundle_ref, intake.receipt_ref)
        for edge in store.get_manifest(ref).inputs
        if edge.role != "data_snapshot"
    )

    panel = load_selected_ukraine_panel_input(
        store,
        selected_ref=selected_ref,
        bundle_ref=intake.method_input_bundle_ref,
        receipt_ref=intake.receipt_ref,
    )

    np.testing.assert_array_equal(panel.outcome, [[1.0, 2.0], [2.0, 3.0]])
    np.testing.assert_array_equal(panel.treatment, [0, 1])
    assert panel.time_treatment == 1
    assert panel.metadata == {"producer_stage": "d2"}


@pytest.mark.parametrize("artifact_key", ["selected", "bundle", "receipt"])
def test_panel_transport_rejects_single_reissued_manifest_profile(
    tmp_path: Path, artifact_key: str
) -> None:
    store, intake = _produce_intake(tmp_path)
    refs = {
        "selected": intake.method_contract_refs["d2_panel_observational"],
        "bundle": intake.method_input_bundle_ref,
        "receipt": intake.receipt_ref,
    }
    ref = refs[artifact_key]
    manifest = store.get_manifest(ref)
    payload = load_core_json_artifact(store, ref)
    probe = intake.stage_receipt_refs["d0_p0"]
    reissued = store.put_json(
        payload,
        PutOptions(
            kind=ref.kind,
            media_type="application/json",
            schema=manifest.artifact_schema,
            inputs=[
                *manifest.inputs,
                InputRef(artifact_id=probe.artifact_id, role="reissued_profile_probe"),
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert reissued.artifact_id == ref.artifact_id
    assert reissued.manifest_profile_sha256 != ref.manifest_profile_sha256
    refs[artifact_key] = reissued

    with pytest.raises(ValueError):
        load_selected_ukraine_panel_input(
            store,
            selected_ref=refs["selected"],
            bundle_ref=refs["bundle"],
            receipt_ref=refs["receipt"],
        )


def test_panel_transport_rejects_reissued_nested_stage_receipt_profile(tmp_path: Path) -> None:
    store, intake = _produce_intake(tmp_path)
    stage_ref = intake.stage_receipt_refs["d2"]
    stage_manifest = store.get_manifest(stage_ref)
    stage_reissued = store.put_json(
        load_core_json_artifact(store, stage_ref),
        PutOptions(
            kind=stage_ref.kind,
            media_type="application/json",
            schema=stage_manifest.artifact_schema,
            producer=ProducerInfo(component="tests.panel_receipt_profile", version="1"),
            inputs=stage_manifest.inputs,
        ),
        return_selected_profile=True,
    )
    assert stage_reissued.artifact_id == stage_ref.artifact_id
    assert stage_reissued.manifest_profile_sha256 != stage_ref.manifest_profile_sha256

    receipt_manifest = store.get_manifest(intake.receipt_ref)
    receipt_inputs = [
        input_ref_from_artifact_ref(stage_reissued, role=edge.role)
        if edge.role == "stage_receipt:d2"
        else edge
        for edge in receipt_manifest.inputs
    ]
    receipt_reissued = store.put_json(
        load_core_json_artifact(store, intake.receipt_ref),
        PutOptions(
            kind=intake.receipt_ref.kind,
            media_type="application/json",
            schema=receipt_manifest.artifact_schema,
            inputs=receipt_inputs,
        ),
        return_selected_profile=True,
    )

    with pytest.raises(ValueError):
        load_selected_ukraine_panel_input(
            store,
            selected_ref=intake.method_contract_refs["d2_panel_observational"],
            bundle_ref=intake.method_input_bundle_ref,
            receipt_ref=receipt_reissued,
        )
