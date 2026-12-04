"""Deciding producer, replay and authority probes for an isolated data-only record."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    input_ref_from_artifact_ref,
)
from polisyos.core.security import tenant_scope
from polisyos.runtime.quality.local_data_only_test import (
    LocalDataOnlyTestEligibility,
    produce_local_data_only_test_eligibility,
    resolve_local_data_only_test_eligibility,
)
from polisyos.runtime.quality.promotion_sequence import validate_canonical_promotion_receipt
from polisyos.scientist.policy_design.current_policy import compare_current_policy
from polisyos.scientist.policy_design.current_policy_inputs import CurrentPolicyTrust, PolicySlice
from polisyos.scientist.policy_design.output import (
    load_policy_artifact_bundle,
    persist_policy_artifact_bundle,
)
from tests._helpers.current_policy import persist_district_access_fixture
from tests._helpers.policy_bundle_views import issue_policy_edition

if TYPE_CHECKING:
    from pathlib import Path

_TENANT = "tenant-local-data-only"
_CELL = "cell-local-data-only"
_RUN = "local-data-only-district-access"
_SCOPE = PolicySlice(district="north", group="resident", channel="counter")


@dataclass(frozen=True)
class _Stand:
    store: FileSystemCAS
    bundle_ref: ArtifactRef
    comparison_ref: ArtifactRef
    receipt_ref: ArtifactRef
    trust: CurrentPolicyTrust

    def resolve(
        self, ref: ArtifactRef | None = None, *, run_id: str = _RUN
    ) -> LocalDataOnlyTestEligibility:
        return resolve_local_data_only_test_eligibility(
            FileSystemCAS(self.store.root),
            ref if ref is not None else self.receipt_ref,
            bundle_ref=self.bundle_ref,
            tenant_id=_TENANT,
            cell_id=_CELL,
            run_id=run_id,
            trust=self.trust,
        )


@pytest.fixture
def stand(tmp_path: Path) -> _Stand:
    store = FileSystemCAS(tmp_path / "CAS")
    edition = issue_policy_edition(
        store, tenant_id=_TENANT, cell_id=_CELL, run_id=_RUN, limited=False
    )
    scoped = store.for_tenant(_TENANT, _CELL)
    with tenant_scope(None, tenant_id=_TENANT, cell_id=_CELL):
        source = persist_district_access_fixture(scoped)
        comparison_ref = compare_current_policy(scoped, source.request, trust=source.rules.trust)
        initial_bundle = load_policy_artifact_bundle(scoped, edition.bundle)
        inputs = list(scoped.get_manifest(edition.bundle).inputs or ())
        inputs.append(
            input_ref_from_artifact_ref(
                comparison_ref, role=f"upstream_audit_ref:{len(initial_bundle.audit_refs)}"
            )
        )
        bundle_ref = persist_policy_artifact_bundle(
            scoped,
            initial_bundle.model_copy(
                update={"audit_refs": [*initial_bundle.audit_refs, comparison_ref]}
            ),
            inputs=inputs,
        )
    receipt_ref = produce_local_data_only_test_eligibility(
        store,
        bundle_ref=bundle_ref,
        comparison_ref=comparison_ref,
        tenant_id=_TENANT,
        cell_id=_CELL,
        run_id=_RUN,
        scope=_SCOPE,
        trust=source.rules.trust,
    )
    return _Stand(store, bundle_ref, comparison_ref, receipt_ref, source.rules.trust)


def test_local_data_only_eligibility_replays_native_observed_cohort(
    stand: _Stand,
    tmp_path: Path,
) -> None:
    receipt = stand.resolve()
    assert receipt.observation.scope == _SCOPE
    assert receipt.comparison_ref == stand.comparison_ref
    assert receipt.authority_purpose == "local_test_publication_only"
    assert (
        receipt.observation.population_cases,
        receipt.observation.registered_cases,
        receipt.observation.completed_cases,
    ) == (250, 220, 180)
    assert "180 of 250 cases completed." in receipt.data_claim
    assert "production_promotion" in receipt.may_not_use_for
    assert validate_canonical_promotion_receipt(receipt.model_dump(mode="json"))
    (tmp_path / "local-data-only-stand.json").write_text(
        json.dumps(
            {
                "cas_root": str(stand.store.root),
                "receipt_ref": stand.receipt_ref.model_dump(mode="json"),
                "source_trust": stand.trust.model_dump(mode="json"),
                "receipt": receipt.model_dump(mode="json"),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def test_local_data_only_eligibility_recomputes_changed_count_with_identical_markers(
    stand: _Stand,
) -> None:
    receipt = stand.resolve()
    payload = receipt.model_dump(mode="json")
    payload["observation"]["completed_cases"] = 250
    scoped = stand.store.for_tenant(_TENANT, _CELL)
    selected = scoped.get_manifest(stand.receipt_ref)
    edited = scoped.put_json(
        payload,
        PutOptions(
            kind=selected.kind,
            media_type=selected.media_type,
            schema=selected.artifact_schema,
            producer=selected.producer,
            inputs=selected.inputs,
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="local_data_only_test_receipt_recompute_mismatch"):
        stand.resolve(edited)


def test_local_data_only_eligibility_rejects_other_profile_and_run(stand: _Stand) -> None:
    receipt = stand.resolve()
    scoped = stand.store.for_tenant(_TENANT, _CELL)
    selected = scoped.get_manifest(stand.receipt_ref)
    edited = scoped.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=selected.kind,
            media_type=selected.media_type,
            schema=selected.artifact_schema,
            producer=selected.producer,
            inputs=[
                input_ref_from_artifact_ref(stand.bundle_ref, role="unrelated_bundle"),
                input_ref_from_artifact_ref(stand.comparison_ref, role="observed_comparison"),
            ],
        ),
        return_selected_profile=True,
    )
    assert edited.artifact_id == stand.receipt_ref.artifact_id
    assert edited.manifest_profile_sha256 != stand.receipt_ref.manifest_profile_sha256
    with pytest.raises(ValueError, match="local_data_only_test_receipt_lineage_mismatch"):
        stand.resolve(edited)
    with pytest.raises(ValueError, match="local_data_only_test_scope_mismatch"):
        stand.resolve(run_id="same-name-other-run")
    with pytest.raises(ValueError, match="local_data_only_test_bundle_run_mismatch"):
        produce_local_data_only_test_eligibility(
            stand.store,
            bundle_ref=stand.bundle_ref,
            comparison_ref=stand.comparison_ref,
            tenant_id=_TENANT,
            cell_id=_CELL,
            run_id="same-name-other-run",
            scope=_SCOPE,
            trust=stand.trust,
        )
