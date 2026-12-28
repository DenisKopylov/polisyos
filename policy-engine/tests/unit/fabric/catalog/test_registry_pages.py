from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.fabric.catalog.contract import DataContract, DataContractCollection, DataType
from polisyos.fabric.catalog.registry import DataContractRegistry


def _registry_with_metrics(
    tmp_path: Path, count: int = 5
) -> tuple[DataContractRegistry, tuple[str, ...]]:
    metric_ids = tuple(f"catalog.metric_{index:03d}" for index in range(count))
    contracts = [
        DataContract(
            metric_id=metric_id,
            display_name=metric_id,
            description=f"Synthetic contract for {metric_id}",
            dtype=DataType.FLOAT,
            source_system="test",
        )
        for metric_id in metric_ids
    ]
    (tmp_path / "data_contracts.json").write_text(
        DataContractCollection(contracts=contracts).model_dump_json(),
        encoding="utf-8",
    )
    return DataContractRegistry(tmp_path), metric_ids


def test_metric_ids_page_returns_only_the_requested_slice(tmp_path: Path) -> None:
    registry, metric_ids = _registry_with_metrics(tmp_path)

    assert registry.metric_ids_page(offset=1, limit=2) == metric_ids[1:3]
    assert registry.metric_ids_page(offset=5, limit=2) == ()
    assert registry.metric_ids_page(offset=0, limit=0) == ()


def test_registry_iteration_does_not_materialize_the_full_values_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    registry, metric_ids = _registry_with_metrics(tmp_path, count=3)

    def _fail_if_values_is_called() -> list[DataContract]:
        raise AssertionError("registry_iteration_materialized_values")

    monkeypatch.setattr(registry._contracts, "values", _fail_if_values_is_called)

    assert tuple(contract.metric_id for contract in registry) == metric_ids
