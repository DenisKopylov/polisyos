from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from polisyos.core.contracts.runtime import LineageRef as RuntimeLineageRef
from polisyos.core.contracts.runtime import QuantityValue
from polisyos.core.contracts.runtime import TemporalRef as RuntimeTemporalRef
from polisyos.core.contracts.runtime import UnitRef as RuntimeUnitRef
from polisyos.fabric.connectors.contracts import SourceFieldAccessPolicy
from polisyos.fabric.evidence.decision_data import (
    AccessRef,
    FabricDecisionData,
    FabricQuantityValue,
    LineageRef,
    QualityRef,
    ReplayRef,
    SourceContractRef,
    TemporalRef,
    TypedGap,
    UnitRef,
    access_ref_from_source_field_policy,
    fabric_claim_to_authored_text,
    fabric_event_to_authored_text,
    fabric_fact_to_quantity_value,
    from_runtime_quantity,
    to_runtime_quantity_value,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def _base_envelope() -> dict[str, object]:
    return {
        "id": "fabric_decision_data:test:effect_size",
        "kind": "quantity",
        "value": FabricQuantityValue(
            point=0.23,
            unit=UnitRef(code="1", system="ucum", display="ratio"),
            semantic_type="effect_size",
            metric_id="effect_size",
        ),
        "source_contract": SourceContractRef(id="worldbank.wdi.generic", version="1.1.0"),
        "quality": QualityRef(status="passed", score=0.97, report_ref="cas://sha256/quality"),
        "lineage": LineageRef(
            id="lin_abc123",
            status="verified",
            compact_summary_ref="/api/v1/lineage/lin_abc123",
            full_graph_ref="/api/v1/lineage/lin_abc123?view=full",
            raw_evidence_refs=["cas://sha256/raw"],
            export_links={"openlineage": "/openlineage", "prov": "/prov"},
        ),
        "access": AccessRef(classification="public", pii_tier="none", redaction="none"),
        "time": TemporalRef(
            valid_at=datetime(2026, 4, 15, 12, tzinfo=UTC),
            tx_at=datetime(2026, 4, 16, 9, 20, tzinfo=UTC),
            branch="main",
        ),
        "replay": ReplayRef(status="replayable", manifest_ref="cas://sha256/replay"),
        "gaps": [],
    }


def test_fabric_decision_data_envelope_serializes_and_converts_to_runtime_quantity() -> None:
    envelope = FabricDecisionData(**_base_envelope())

    payload = envelope.model_dump(mode="json")
    assert payload["quality"]["status"] == "passed"
    assert payload["lineage"]["raw_evidence_refs"] == ["cas://sha256/raw"]
    assert payload["time"]["branch"] == "main"

    runtime_quantity = to_runtime_quantity_value(envelope)
    assert runtime_quantity.point == 0.23
    assert runtime_quantity.unit.code == "1"
    assert runtime_quantity.lineage.status == "verified"
    assert runtime_quantity.time is not None
    assert runtime_quantity.time.branch == "main"


@pytest.mark.parametrize(
    "source_time",
    [
        None,
        RuntimeTemporalRef(
            valid_at=datetime(2026, 4, 15, 12, tzinfo=UTC),
            tx_at=datetime(2026, 4, 16, 9, 20, tzinfo=UTC),
            branch="main",
        ),
    ],
    ids=["missing", "recorded"],
)
def test_unscoped_decision_quantity_preserves_bound_source_time(
    source_time: RuntimeTemporalRef | None,
) -> None:
    quantity = QuantityValue(
        point=120,
        metric_id="cost",
        unit=RuntimeUnitRef(code="[USD]"),
        lineage=RuntimeLineageRef(id="selected-cost", status="pending"),
        time=source_time,
    )

    result = from_runtime_quantity(
        quantity,
        index=0,
        source_contract=SourceContractRef(id="local.selected", version="1.0.0"),
        temporal_scope=None,
    )

    expected_time = (
        source_time.model_dump() if source_time is not None else TemporalRef().model_dump()
    )
    assert result.time.model_dump() == expected_time
    assert result.lineage.id == quantity.lineage.id
    assert result.lineage.status == quantity.lineage.status
    assert result.lineage.artifact_ref is None
    assert result.lineage.artifact_ref_provenance is None


def test_schema_snapshot_is_current_and_parseable() -> None:
    schema_path = REPO_ROOT / "schemas" / "fabric" / "trust_envelope.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    assert schema["x-schema-version"] == "fabric.trust_envelope.v1"
    assert schema["title"] == "FabricDecisionData"
    assert "quality" in schema["properties"]
    assert "lineage" in schema["properties"]


@pytest.mark.parametrize(
    ("gap", "message"),
    [
        ({"status": "untraced", "reason_code": "missing_lineage"}, "owner"),
        (
            {"status": "unknown_quality", "quality_surface": "metric"},
            "remediation_link",
        ),
        ({"status": "restricted", "access_policy": "policy"}, "redaction_behavior"),
        ({"status": "non_replayable", "source_reason": "api"}, "retention_alternative"),
        ({"status": "unsupported_temporal_scope"}, "capability_endpoint"),
    ],
)
def test_typed_gap_states_require_reason_metadata(
    gap: dict[str, str],
    message: str,
) -> None:
    with pytest.raises(ValidationError, match=message):
        TypedGap.model_validate(gap)


def test_envelope_requires_matching_gap_for_unknown_states() -> None:
    payload = _base_envelope()
    payload["lineage"] = LineageRef(
        id="lin_missing",
        status="untraced",
        reason_code="source_lineage_missing",
        owner="@fabric-owners",
    )

    with pytest.raises(ValidationError, match="matching untraced gap"):
        FabricDecisionData(**payload)

    payload["gaps"] = [
        TypedGap(
            status="untraced",
            reason_code="source_lineage_missing",
            owner="@fabric-owners",
        )
    ]
    envelope = FabricDecisionData(**payload)
    assert envelope.gaps[0].status == "untraced"


def test_temporal_ref_rejects_naive_datetime() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        TemporalRef(valid_at=datetime(2026, 4, 15, 12))


def test_access_ref_can_be_derived_from_source_field_policy() -> None:
    contract = SimpleNamespace(
        security=SimpleNamespace(
            field_policies=(
                SourceFieldAccessPolicy(
                    field_id="worldbank.wdi.generic.value",
                    classification="confidential",
                    redaction="masked",
                    policy_ref="fabric.access.policy.value",
                    reason="Restricted decision-bearing field.",
                ),
            )
        )
    )

    access = access_ref_from_source_field_policy(
        contract,
        field_id="worldbank.wdi.generic.value",
    )

    assert access.classification == "confidential"
    assert access.redaction == "masked"
    assert access.policy_ref == "fabric.access.policy.value"


def test_fabric_fact_event_and_claim_mapping_helpers() -> None:
    quantity = fabric_fact_to_quantity_value(
        {
            "fact_id": "world.fact.gdp",
            "value": 123.4,
            "unit": {"code": "[USD]", "system": "ucum", "display": "USD"},
            "semantic_type": "gdp",
        }
    )
    claim_text = fabric_claim_to_authored_text(
        {"claim_text": "GDP increased in the observed period.", "claim_type": "finding"}
    )
    event_text = fabric_event_to_authored_text(
        {"event_type": "snapshot", "description": "Snapshot materialized"}
    )

    assert quantity.metric_id == "world.fact.gdp"
    assert quantity.unit.code == "[USD]"
    assert claim_text.semantic_type == "finding"
    assert event_text.text == "Snapshot materialized"


def test_quantity_mapping_preserves_structural_fact_payload_compatibility() -> None:
    """Legacy structural objects are normalized without generic reflection authority."""

    @dataclass(frozen=True)
    class StructuralFact:
        fact_id: str
        value: str
        unit: dict[str, str]
        semantic_type: str

    value = fabric_fact_to_quantity_value(
        StructuralFact(
            fact_id="world.fact.gdp",
            value="123.4",
            unit={"code": "[USD]", "system": "ucum", "display": "USD"},
            semantic_type="gdp",
        )
    )
    assert value.point == 123.4
    assert value.metric_id == "world.fact.gdp"
    assert value.unit.code == "[USD]"
