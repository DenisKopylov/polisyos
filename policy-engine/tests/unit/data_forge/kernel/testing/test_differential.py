from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from polisyos.data_forge.read_api.academic import (
    AcademicShadowDiff,
    compare_academic_shadow_bundles,
    load_academic_shadow_bundle,
)
from polisyos.data_forge.read_api.catalog import (
    CatalogShadowDiff,
    compare_catalog_shadow_bundles,
    load_catalog_shadow_bundle,
)
from polisyos.data_forge.read_api.legal import (
    LegalShadowDiff,
    compare_lex_shadow_bundles,
    load_lex_shadow_bundle,
)
from polisyos.data_forge.read_api.ukraine import (
    UkraineShadowDiff,
    compare_ukraine_shadow_bundles,
    load_ukraine_shadow_bundle,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    type ShadowDiff = AcademicShadowDiff | CatalogShadowDiff | LegalShadowDiff | UkraineShadowDiff


_EXACT_LIMIT = 2**53
_SOURCE_ID = r"publisher\unit.v1"


def _write_bundle(root: Path, *, index_file: str, step: int) -> None:
    publish = root / "publish"
    publish.mkdir(parents=True)
    readiness_path = "publish/consumer_readiness.json"
    (publish / index_file).write_text(
        json.dumps(
            {
                "extra": {
                    "readiness_report": readiness_path,
                    "consumer_readiness_manifest": readiness_path,
                }
            }
        ),
        encoding="utf-8",
    )
    metrics = {
        "seats": {"filled": 10 + step},
        "seats.filled": 20 + 2 * step,
        r"seats\.filled": 30 + 3 * step,
        "events": _EXACT_LIMIT + step,
        "mixed": _EXACT_LIMIT + 1 if step else float(_EXACT_LIMIT),
        "decimal": 0.5 + step / 4,
        "bool_status": not step,
    }
    table_counts = {
        "events": _EXACT_LIMIT + step,
        "group.v1": 13 + step,
        "added" if step else "removed": _EXACT_LIMIT + 1,
    }
    (root / readiness_path).write_text(
        json.dumps(
            {
                "benchmark_metrics": metrics,
                "quality_summary": metrics,
                "table_counts": table_counts,
                "source_summaries": [
                    {
                        "source_id": _SOURCE_ID,
                        "observation_count": _EXACT_LIMIT + step,
                        "records": _EXACT_LIMIT + step,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("domain", "load", "compare"),
    [
        ("academic", load_academic_shadow_bundle, compare_academic_shadow_bundles),
        ("catalog", load_catalog_shadow_bundle, compare_catalog_shadow_bundles),
        ("legal", load_lex_shadow_bundle, compare_lex_shadow_bundles),
        ("ukraine", load_ukraine_shadow_bundle, compare_ukraine_shadow_bundles),
    ],
)
def test_persisted_shadow_diff_preserves_numeric_leaf_paths_and_precision[Bundle](
    tmp_path: Path,
    domain: str,
    load: Callable[[Path], Bundle],
    compare: Callable[[Bundle, Bundle], ShadowDiff],
) -> None:
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    index_file = "bundle.json" if domain == "ukraine" else "manifest.json"
    _write_bundle(baseline, index_file=index_file, step=0)
    _write_bundle(candidate, index_file=index_file, step=1)
    diff = compare(load(baseline), load(candidate))

    expected: dict[str, int | float] = {}
    if domain != "ukraine":
        prefix = "quality" if domain == "legal" else "benchmark"
        expected.update(
            {
                rf"{prefix}.seats.filled": 1,
                rf"{prefix}.seats\.filled": 2,
                rf"{prefix}.seats\\\.filled": 3,
                f"{prefix}.events": 1,
                f"{prefix}.mixed": 1.0,
                f"{prefix}.decimal": 0.25,
            }
        )
    if domain != "academic":
        expected.update(
            {
                "table_counts.events": 1,
                r"table_counts.group\.v1": 1,
                "table_counts.added": _EXACT_LIMIT + 1,
                "table_counts.removed": -(_EXACT_LIMIT + 1),
            }
        )
    if domain in {"catalog", "ukraine"}:
        source_counter = "observation_count" if domain == "catalog" else "records"
        expected[rf"source.publisher\\unit\.v1.{source_counter}"] = 1

    assert diff.has_changes
    wire = diff.model_dump_json()
    loaded_delta = type(diff).model_validate_json(wire).metric_deltas
    assert loaded_delta == expected
    assert {key: type(value) for key, value in loaded_delta.items()} == {
        key: type(value) for key, value in expected.items()
    }
    historical_wire = json.loads(wire)
    historical_wire["metric_deltas"] = {"historical.counter": 1.0}
    historical = type(diff).model_validate_json(json.dumps(historical_wire))
    assert type(historical.metric_deltas["historical.counter"]) is float
