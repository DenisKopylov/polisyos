from __future__ import annotations

import asyncio
from decimal import Decimal

import numpy as np
import pytest

from polisyos.common.canonical_profile import CanonicalProfileRefusalError

jax = pytest.importorskip("jax")
import jax.numpy as jnp

from polisyos.core.artifacts._manifest_lifecycle import ManifestLifecycle
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import InputRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import from_canonical_bytes
from polisyos.core.contracts.fabric import DataSnapshot
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.execute import SnapshotStateLayoutError
from polisyos.foundry.execute import executor as executor_module
from polisyos.foundry.execute.executor import put_state_snapshot
from polisyos.ir.governance.selector_expr import SelectorPredicate
from polisyos.ir.kernel.values import MoneyValue
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.scientist.agent.feasibility import NullFeasibilityProbe, StateSnapshotFeasibilityProbe


def run(coro):
    return asyncio.run(coro)


def _build_data_snapshot_ref(cas: FileSystemCAS) -> str:
    state = GlobalState.empty(n_agents=5, seed=42)
    state = state.replace(
        agents=state.agents.replace(
            income=jnp.array([100.0, 500.0, 1200.0, 1800.0, 2500.0], dtype=jnp.float32),
            active=jnp.array([True, True, True, True, True], dtype=jnp.bool_),
        )
    )

    state_snapshot_ref = put_state_snapshot(cas, state=state, step=0)
    data_snapshot = DataSnapshot(data_ref=state_snapshot_ref)
    data_snapshot_ref = cas.put_json(
        data_snapshot.model_dump(mode="json"),
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
    )
    return str(data_snapshot_ref.artifact_id)


def test_state_snapshot_probe_rejects_foreign_data_snapshot_owner(tmp_path) -> None:
    cas = FileSystemCAS(tmp_path)
    data_snapshot_ref = _build_data_snapshot_ref(cas)
    payload = DataSnapshot.model_validate(
        from_canonical_bytes(cas.get_bytes(ArtifactID.model_validate(data_snapshot_ref)))
    ).model_copy(update={"stats": {"foreign_owner_probe": True}})
    foreign_ref = cas.put_json(
        payload,
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name="polisyos.other.DataSnapshot",
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
    )

    probe = StateSnapshotFeasibilityProbe(cas)
    with pytest.raises(
        CanonicalProfileRefusalError,
        match="canon_profile_typed_artifact_schema_name_mismatch",
    ):
        probe._load_state_for_snapshot(str(foreign_ref.artifact_id))


def _tamper_snapshot_lineage(cas: FileSystemCAS, data_snapshot_ref: str) -> None:
    data_snapshot = DataSnapshot.model_validate(
        from_canonical_bytes(cas.get_bytes(ArtifactID.model_validate(data_snapshot_ref)))
    )
    snapshot_ref = data_snapshot.data_ref
    manifest = cas.get_manifest(snapshot_ref.artifact_id)
    _blob_path, manifest_path = cas._paths(snapshot_ref.artifact_id)
    manifest_path.write_bytes(
        ManifestLifecycle.to_bytes(
            manifest.model_copy(
                update={
                    "inputs": [
                        InputRef(
                            artifact_id=ArtifactID.from_sha256_hex("a" * 64),
                            role="tampered_context",
                        ),
                        *manifest.inputs[1:],
                    ]
                }
            )
        )
    )


def test_state_snapshot_probe_refuses_sparse_method_input_as_agent_state(tmp_path) -> None:
    cas = FileSystemCAS(tmp_path)
    state_snapshot_ref = put_state_snapshot(
        cas,
        state={
            "baseline": np.asarray([1.0, 2.0], dtype=np.float64),
            "scenario": np.asarray([2.0, 3.0], dtype=np.float64),
        },
        step=0,
    )
    data_snapshot = DataSnapshot(data_ref=state_snapshot_ref)
    data_snapshot_ref = cas.put_json(
        data_snapshot.model_dump(mode="json"),
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
    )
    probe = StateSnapshotFeasibilityProbe(cas)

    with pytest.raises(ValueError, match="cannot be reconstructed as agent state"):
        probe._load_state_for_snapshot(str(data_snapshot_ref.artifact_id))


def test_state_snapshot_probe_counts_matching_agents(tmp_path) -> None:
    cas = FileSystemCAS(tmp_path)
    data_snapshot_ref = _build_data_snapshot_ref(cas)

    probe = StateSnapshotFeasibilityProbe(cas)
    selector = SelectorPredicate(
        field="income",
        operator=SelectorOperator.LESS_THAN,
        value="1000",
    )

    result = run(
        probe.count_matching_agents(
            selector_expr=selector,
            data_snapshot_ref=data_snapshot_ref,
        )
    )

    assert result.matching_count == 2
    assert result.total_count == 5
    assert 0.39 <= result.match_ratio <= 0.41


def test_state_snapshot_probe_attribute_and_budget_checks(tmp_path) -> None:
    cas = FileSystemCAS(tmp_path)
    data_snapshot_ref = _build_data_snapshot_ref(cas)

    probe = StateSnapshotFeasibilityProbe(cas)
    selector = SelectorPredicate(
        field="income",
        operator=SelectorOperator.GREATER_EQUAL,
        value="1200",
    )

    has_income = run(
        probe.check_attribute_exists(
            attribute_name="income",
            data_snapshot_ref=data_snapshot_ref,
        )
    )
    has_unknown = run(
        probe.check_attribute_exists(
            attribute_name="unknown_field",
            data_snapshot_ref=data_snapshot_ref,
        )
    )
    budget = run(
        probe.estimate_budget_impact(
            selector_expr=selector,
            amount_per_agent=MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            data_snapshot_ref=data_snapshot_ref,
            budget_limit=MoneyValue(amount=Decimal("250"), currency="USD", nominal_year=2026),
        )
    )

    assert has_income is True
    assert has_unknown is False
    assert budget.matching_count == 3
    assert budget.estimated_total_cost == 300.0
    assert budget.feasible is False
    assert budget.status == "measured"


@pytest.mark.parametrize(
    ("amount_per_agent", "budget_limit"),
    [
        (
            MoneyValue(amount=Decimal("-1"), currency="USD", nominal_year=2026),
            MoneyValue(amount=Decimal("250"), currency="USD", nominal_year=2026),
        ),
        (float("nan"), MoneyValue(amount=Decimal("250"), currency="USD", nominal_year=2026)),
        (float("inf"), MoneyValue(amount=Decimal("250"), currency="USD", nominal_year=2026)),
        (
            MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            MoneyValue(amount=Decimal("-1"), currency="USD", nominal_year=2026),
        ),
        (
            MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            float("nan"),
        ),
        (
            MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            float("inf"),
        ),
    ],
)
def test_state_snapshot_probe_preserves_invalid_budget_inputs_as_unknown(
    tmp_path,
    amount_per_agent: object,
    budget_limit: object,
) -> None:
    cas = FileSystemCAS(tmp_path)
    data_snapshot_ref = _build_data_snapshot_ref(cas)
    probe = StateSnapshotFeasibilityProbe(cas)
    selector = SelectorPredicate(
        field="income",
        operator=SelectorOperator.GREATER_EQUAL,
        value="1200",
    )

    result = run(
        probe.estimate_budget_impact(
            selector_expr=selector,
            amount_per_agent=amount_per_agent,
            data_snapshot_ref=data_snapshot_ref,
            budget_limit=budget_limit,
        )
    )

    assert result.status == "unknown"
    assert result.feasible is None
    assert result.estimated_total_cost is None
    assert "unknown" in result.query_description


@pytest.mark.parametrize(
    "budget_limit",
    [
        MoneyValue(amount=Decimal("250"), currency="EUR", nominal_year=2026),
        MoneyValue(amount=Decimal("250"), currency="USD", nominal_year=2025),
        MoneyValue(amount=Decimal("250"), currency="USD"),
    ],
    ids=["currency-mismatch", "year-mismatch", "missing-year"],
)
def test_state_snapshot_probe_preserves_incommensurate_budget_units_as_unknown(
    tmp_path,
    budget_limit: MoneyValue,
) -> None:
    cas = FileSystemCAS(tmp_path)
    data_snapshot_ref = _build_data_snapshot_ref(cas)
    probe = StateSnapshotFeasibilityProbe(cas)
    selector = SelectorPredicate(
        field="income",
        operator=SelectorOperator.GREATER_EQUAL,
        value="1200",
    )

    result = run(
        probe.estimate_budget_impact(
            selector_expr=selector,
            amount_per_agent=MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            data_snapshot_ref=data_snapshot_ref,
            budget_limit=budget_limit,
        )
    )

    assert result.status == "unknown"
    assert result.feasible is None
    assert result.estimated_total_cost is None


def test_state_snapshot_probe_does_not_call_snapshot_access_failure_missing_field(tmp_path) -> None:
    probe = StateSnapshotFeasibilityProbe(FileSystemCAS(tmp_path))

    result = run(
        probe.check_attribute_exists(
            attribute_name="income",
            data_snapshot_ref="sha256:" + ("0" * 64),
        )
    )

    assert result is None


def test_null_feasibility_probe_preserves_unknown_as_unknown() -> None:
    probe = NullFeasibilityProbe()
    selector = SelectorPredicate(
        field="income",
        operator=SelectorOperator.GREATER_EQUAL,
        value="1200",
    )

    exists = run(
        probe.check_attribute_exists(
            attribute_name="income",
            data_snapshot_ref="snapshot://unavailable",
        )
    )
    population = run(
        probe.count_matching_agents(
            selector_expr=selector,
            data_snapshot_ref="snapshot://unavailable",
        )
    )
    budget = run(
        probe.estimate_budget_impact(
            selector_expr=selector,
            amount_per_agent=MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            data_snapshot_ref="snapshot://unavailable",
            budget_limit=MoneyValue(amount=Decimal("250"), currency="USD", nominal_year=2026),
        )
    )

    assert exists is None
    assert population.status == "unknown"
    assert budget.status == "unknown"
    assert budget.feasible is None


def test_state_snapshot_probe_does_not_raw_fallback_on_2_1_lineage_failure(tmp_path) -> None:
    cas = FileSystemCAS(tmp_path)
    data_snapshot_ref = _build_data_snapshot_ref(cas)
    _tamper_snapshot_lineage(cas, data_snapshot_ref)

    probe = StateSnapshotFeasibilityProbe(cas)
    selector = SelectorPredicate(
        field="income",
        operator=SelectorOperator.LESS_THAN,
        value="1000",
    )

    result = run(
        probe.count_matching_agents(
            selector_expr=selector,
            data_snapshot_ref=data_snapshot_ref,
        )
    )

    assert result.matching_count == -1
    assert result.total_count == -1


def test_state_snapshot_probe_catches_public_layout_error_for_legacy_fallback(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cas = FileSystemCAS(tmp_path)
    data_snapshot_ref = _build_data_snapshot_ref(cas)

    def reject_canonical_reconstruction(*_args: object, **_kwargs: object) -> None:
        raise SnapshotStateLayoutError("fixture layout needs legacy decoding")

    monkeypatch.setattr(executor_module, "load_state_snapshot", reject_canonical_reconstruction)
    probe = StateSnapshotFeasibilityProbe(cas)
    selector = SelectorPredicate(
        field="income",
        operator=SelectorOperator.LESS_THAN,
        value="1000",
    )

    result = run(
        probe.count_matching_agents(
            selector_expr=selector,
            data_snapshot_ref=data_snapshot_ref,
        )
    )

    assert result.matching_count == 2
    assert result.total_count == 5
