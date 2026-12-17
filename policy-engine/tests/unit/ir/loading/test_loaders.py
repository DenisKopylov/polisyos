"""The loading compatibility API delegates current-version admission to Trinity."""

from __future__ import annotations

import pytest

from polisyos.ir.loading.loaders import (
    PolicyLoadError,
    load_policy,
    load_trinity,
    load_trinity_bundle,
)
from polisyos.ir.trinity import TRINITY_BUNDLE_SCHEMA_VERSION, TrinityBundle
from polisyos.ir.trinity.loaders import (
    TrinityLoadError,
)
from polisyos.ir.trinity.loaders import (
    load_trinity_bundle as load_current_trinity_bundle,
)

ZERO_REF = "sha256:" + "0" * 64


def _bundle_payload() -> dict[str, object]:
    return {
        "schema_version": TRINITY_BUNDLE_SCHEMA_VERSION,
        "problem_frame": {
            "schema_version": "1.0",
            "problem_id": "pf_demo",
            "domain": "custom",
            "objectives": [],
            "kpis": [],
            "success_criteria": [],
            "hard_constraints": [],
            "soft_constraints": [],
            "stakeholders": [],
            "labels": [],
            "notes": [],
        },
        "policy_spec": {
            "schema_version": "1.0",
            "policy_id": "ps_demo",
            "interventions": [],
            "mechanism_bindings": [],
            "parameters": [],
            "labels": [],
            "notes": [],
        },
        "model_spec": {
            "schema_version": "1.0",
            "model_id": "ms_demo",
            "data_snapshot_ref": ZERO_REF,
            "registry_bundle_ref": None,
            "assumptions": [],
            "labels": [],
            "notes": [],
        },
    }


def test_loading_compatibility_entrypoints_use_current_owner() -> None:
    payload = _bundle_payload()
    bundle, report = load_trinity_bundle(payload)

    assert report is None
    assert isinstance(bundle, TrinityBundle)
    assert load_current_trinity_bundle(payload) == bundle
    assert load_policy(payload) == bundle
    assert load_trinity(payload) == bundle

    selected = load_current_trinity_bundle(bundle)
    assert selected is bundle
    assert load_policy(bundle) is bundle
    assert load_trinity_bundle(bundle) == (bundle, None)


@pytest.mark.parametrize("schema_version", ["0.9", "2.0"])
def test_compatibility_and_canonical_loaders_reject_noncurrent_versions(
    schema_version: str,
) -> None:
    payload = _bundle_payload()
    payload["schema_version"] = schema_version

    with pytest.raises(PolicyLoadError, match="Unsupported schema_version"):
        load_policy(payload)
    with pytest.raises(PolicyLoadError, match="Unsupported schema_version"):
        load_trinity_bundle(payload)
    with pytest.raises(PolicyLoadError, match="Unsupported schema_version"):
        load_trinity(payload)
    with pytest.raises(TrinityLoadError, match="Unsupported schema_version"):
        load_current_trinity_bundle(payload)
