"""Check that v3 package receipts retain their exact admitted work profile."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import FileSystemCAS, PutOptions, SchemaInfo
from polisyos.core.contracts import resolve_limit
from polisyos.runtime.quality import policy_package as owner
from polisyos.runtime.quality.legal_action_applicability import LegalActionScope
from polisyos.runtime.quality.policy_package import PolicyPackageRequest
from polisyos.runtime.quality.policy_package_work import PACKAGE_WORK_OPERATION, PACKAGE_WORK_UNIT

if TYPE_CHECKING:
    from pathlib import Path


def test_profile_roundtrip_is_bound_to_the_v3_receipt(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    search = store.put_json(
        {"source": "search"},
        PutOptions(kind="test.search", media_type="application/json"),
        return_selected_profile=True,
    )
    capacity = store.put_json(
        {"source": "capacity"},
        PutOptions(kind="test.capacity", media_type="application/json"),
        return_selected_profile=True,
    )
    request = PolicyPackageRequest(
        search_ref=search,
        candidate_id="candidate",
        model_id="model",
        legal_refs={},
        legal_scope=LegalActionScope(
            jurisdiction="test",
            territory="test",
            population="resident",
            purpose="test",
            recipient="office",
        ),
        capacity_ref=capacity,
        channel="counter",
        resource_metric_id="access",
        as_of=date(2026, 1, 1),
        known_at=datetime(2026, 1, 1, tzinfo=UTC),
        removed_measures=tuple(f"p{i}" for i in range(7)),
    )
    profile = resolve_limit(
        operation=PACKAGE_WORK_OPERATION,
        unit=PACKAGE_WORK_UNIT,
        constraints={"executor": 38},
        profile_version="receipt-test.v1",
    )
    record = owner._Receipt(
        request=request, rule_version=owner._EXTENDED_RULE, arms=(), work_profile=profile
    )

    def save(*, version: str):
        return store.put_json(
            record.model_dump(mode="json"),
            PutOptions(
                kind=record.ARTIFACT_KIND,
                media_type=record.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(name=record.ARTIFACT_SCHEMA_NAME, version=version),
                producer=owner._EXTENDED_PACKAGE_PRODUCER,
                inputs=owner._inputs(record),
            ),
            return_selected_profile=True,
        )

    assert owner._read_package_receipt(store, save(version="3.0")) == record
    with pytest.raises(ValueError, match="package_selected_receipt_owner_or_inputs_mismatch"):
        owner._read_package_receipt(store, save(version="2.0"))
    with pytest.raises(ValueError, match="package_extended_work_receipt_profile_mismatch"):
        owner._Receipt(request=request, rule_version=owner._RULE, arms=(), work_profile=profile)
