"""Tests for Phase 2.5 data transformation pipeline."""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest

try:
    from hypothesis import HealthCheck, given, settings
    from hypothesis import strategies as st

    HYPOTHESIS_AVAILABLE = True
except ModuleNotFoundError:  # pragma: no cover - optional dependency
    HYPOTHESIS_AVAILABLE = False

from polisyos.fabric.connectors.contracts import (
    Additivity,
    DataSchema,
    FieldSpec,
    SchemaType,
    SchemaVersion,
    TimeGranularity,
)
from polisyos.fabric.connectors.transform import (
    AggregationTransform,
    CodeHarmonizationTransform,
    CompiledPipeline,
    CompletenessRule,
    DataTransform,
    ImputationStrategy,
    ImputationTransform,
    TemporalType,
    TransformContext,
    TransformError,
    TransformLineage,
    TransformPipeline,
    TransformStage,
    ValidationTransform,
)


@pytest.fixture
def sample_schema_daily() -> DataSchema:
    return DataSchema(
        schema_id="test.daily",
        version=SchemaVersion(1, 0, 0),
        fields=(
            FieldSpec(name="date", data_type=SchemaType.DATETIME),
            FieldSpec(name="store_id", data_type=SchemaType.STRING),
            FieldSpec(
                name="inventory",
                data_type=SchemaType.FLOAT64,
                additivity=Additivity.SEMI_ADDITIVE,
            ),
            FieldSpec(name="sales", data_type=SchemaType.FLOAT64),
        ),
        primary_key=("date",),
        time_dimension="date",
        time_granularity=TimeGranularity.DAILY,
    )


def test_builder_pattern_chaining() -> None:
    pipeline = (
        TransformPipeline().normalize(field_mappings={"A": "a"}).impute_missing(strategy="linear")
    )

    assert len(pipeline._stages) == 2
    assert pipeline._stages[1].dependencies == [pipeline._stages[0].name]


def test_topological_sort_stable_for_independent_nodes() -> None:
    pipeline = TransformPipeline(auto_chain=False)

    pipeline.normalize(field_mappings={"A": "a"})
    pipeline.impute_missing(strategy="linear")
    pipeline.validate(rules=[CompletenessRule("a")])

    compiled = pipeline.compile()
    assert compiled.execution_order == [
        pipeline._stages[0].name,
        pipeline._stages[1].name,
        pipeline._stages[2].name,
    ]
    assert all(not stage.dependencies for stage in compiled.stages)


class _AffineTransform(DataTransform):
    def __init__(self, name: str, *, scale: int = 1, offset: int = 0) -> None:
        self._name = name
        self._scale = scale
        self._offset = offset

    @property
    def name(self) -> str:
        return self._name

    def apply(
        self,
        data: pd.DataFrame,
        context: TransformContext,
    ) -> tuple[pd.DataFrame, TransformLineage, list[str]]:
        del context
        result = data.assign(value=data["value"] * self._scale + self._offset)
        now = datetime.now(UTC)
        lineage = TransformLineage(
            stage_name=self.name,
            started_at=now,
            completed_at=now,
            input_row_count=len(data),
            output_row_count=len(result),
            parameters={"scale": self._scale, "offset": self._offset},
        )
        return result, lineage, []


def _affine_branch_pipeline(stage_count: int, *, fails: bool) -> TransformPipeline:
    pipeline = (
        TransformPipeline()
        .add_stage(_AffineTransform("root", offset=1), name="root")
        .add_stage(_AffineTransform("main", offset=2), name="main")
    )
    branch_names = ("branch_0", "branch_1")[:stage_count]

    def build_branch(local: TransformPipeline) -> None:
        for name, offset in zip(branch_names, (10, 100), strict=False):
            local.add_stage(_AffineTransform(name, offset=offset), name=name)
        if fails:
            raise ValueError("branch callback failed")

    if fails:
        with pytest.raises(ValueError, match="branch callback failed"):
            pipeline.branch(build_branch, depends_on=["root"])
    else:
        branch_tail = pipeline.branch(build_branch, depends_on=["root"])
        assert branch_tail == ([branch_names[-1]] if branch_names else ["root"])
    return pipeline.add_stage(_AffineTransform("resume", scale=2), name="resume")


@pytest.mark.parametrize("stage_count", [0, 1, 2])
@pytest.mark.parametrize("fails", [False, True])
def test_branch_preserves_the_main_chain_and_registered_steps(
    stage_count: int,
    fails: bool,
) -> None:
    pipeline = _affine_branch_pipeline(stage_count, fails=fails)
    branch_names = ("branch_0", "branch_1")[:stage_count]
    result = pipeline.apply(pd.DataFrame({"value": [1]}))
    assert result.data["value"].tolist() == [[8, 28, 128][stage_count]]
    stages = {stage.name: stage for stage in pipeline.compile().stages}
    assert set(stages) == {"root", "main", "resume", *branch_names}
    assert stages["resume"].dependencies == ["main"]
    assert stages["resume"].order_index == 2 + stage_count
    for name, parent in zip(branch_names, ("root", "branch_0"), strict=False):
        assert stages[name].dependencies == [parent]
    assert [
        stage.stage_name for stage in result.lineage.parent_lineages
    ] == pipeline.compile().execution_order


def test_ingestion_uses_recovered_transform_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    from polisyos.fabric import ingestion
    from polisyos.ir.connectors import DataVersion, FetchResult, VersionStrategy

    monkeypatch.setitem(
        ingestion._TRANSFORM_PIPELINE_REGISTRY,
        "test-recovered-branch",
        lambda: _affine_branch_pipeline(2, fails=True),
    )
    pipeline = ingestion._load_transform_pipeline("test-recovered-branch")
    source = pd.DataFrame({"value": [1]})
    now = datetime.now(UTC)
    fetched = FetchResult(
        data=source,
        row_count=1,
        schema_id="test.chain",
        schema_version="1.0.0",
        version=DataVersion(
            strategy=VersionStrategy.TIMESTAMP,
            value=now.isoformat(),
            timestamp=now,
        ),
        fetched_at=now,
        completeness=1.0,
    )

    transformed, graph, warnings, quarantined = ingestion._apply_transform_pipeline(
        fetched,
        pipeline,
        connector_id="test-chain",
        dataset_id="test.recovery",
    )

    assert transformed.data["value"].tolist() == [128]
    assert source["value"].tolist() == [1]
    assert transformed.row_count == 1
    assert transformed.version == fetched.version
    assert graph is not None
    assert (warnings, quarantined) == ([], 0)


def test_nested_branch_restores_its_parent_and_fork_returns_both_tails() -> None:
    transform = ValidationTransform(rules=[])
    pipeline = (
        TransformPipeline().add_stage(transform, name="root").add_stage(transform, name="main")
    )

    def build_nested(local: TransformPipeline) -> None:
        local.add_stage(transform, name="nested")
        raise LookupError("nested callback failed")

    def build_left(local: TransformPipeline) -> None:
        local.add_stage(transform, name="left")
        with pytest.raises(LookupError, match="nested callback failed"):
            local.branch(build_nested, depends_on=["root"])
        local.add_stage(transform, name="left_end")

    def build_right(local: TransformPipeline) -> None:
        local.add_stage(transform, name="right")

    tails = pipeline.fork([build_left, build_right], depends_on=["root"])
    assert tails == ["left_end", "right"]
    pipeline.add_stage(transform, name="main_end").join(transform, name="merge", depends_on=tails)
    stages = {stage.name: stage.dependencies for stage in pipeline.compile().stages}
    assert stages == {
        "root": [],
        "main": ["root"],
        "left": ["root"],
        "nested": ["root"],
        "right": ["root"],
        "main_end": ["main"],
        "left_end": ["left"],
        "merge": ["left_end", "right"],
    }


def test_failed_fork_keeps_prior_stages_and_skips_later_builders() -> None:
    transform = ValidationTransform(rules=[])
    pipeline = (
        TransformPipeline().add_stage(transform, name="root").add_stage(transform, name="main")
    )

    def build_first(local: TransformPipeline) -> None:
        local.add_stage(transform, name="first")

    def fail_next(local: TransformPipeline) -> None:
        local.add_stage(transform, name="partial")
        raise ValueError("fork callback failed")

    def unreachable(_local: TransformPipeline) -> None:
        pytest.fail("fork invoked a later builder after a callback failed")

    with pytest.raises(ValueError, match="fork callback failed"):
        pipeline.fork([build_first, fail_next, unreachable], depends_on=["root"])
    pipeline.add_stage(transform, name="resume")
    stages = {stage.name: stage.dependencies for stage in pipeline.compile().stages}
    assert stages["first"] == stages["partial"] == ["root"]
    assert stages["resume"] == ["main"]


def test_rejected_stage_keeps_previous_build_state() -> None:
    transform = ValidationTransform(rules=[])
    pipeline = TransformPipeline().add_stage(transform, name="root")
    compiled = pipeline.compile()

    with pytest.raises(TransformError, match="Stage name 'root' already exists"):
        pipeline.add_stage(transform, name="root")
    with pytest.raises(TransformError, match="Dependency 'missing' not found"):
        pipeline.add_stage(transform, name="rejected", depends_on=["missing"])

    assert pipeline.compile() is compiled
    assert pipeline.add_stage(transform, name="next") is pipeline
    assert pipeline.compile().stages[-1].dependencies == ["root"]


def test_compiled_pipeline_execute_uses_topological_execution_order() -> None:
    history: list[str] = []

    class AddColumnTransform(DataTransform):
        def __init__(self, stage_name: str, required_column: str | None = None) -> None:
            self._stage_name = stage_name
            self._required_column = required_column

        @property
        def name(self) -> str:
            return self._stage_name

        def apply(
            self,
            data: pd.DataFrame,
            context: TransformContext,
        ) -> tuple[pd.DataFrame, TransformLineage, list[str]]:
            del context
            if self._required_column is not None and self._required_column not in data.columns:
                raise TransformError(f"missing required column {self._required_column}")
            history.append(self._stage_name)
            result = data.copy()
            result[self._stage_name] = len(history)
            now = datetime.now(UTC)
            return (
                result,
                TransformLineage(
                    stage_name=self._stage_name,
                    started_at=now,
                    completed_at=now,
                    input_row_count=len(data),
                    output_row_count=len(result),
                    parameters={},
                ),
                [],
            )

    compiled = CompiledPipeline(
        stages=[
            TransformStage(
                name="b",
                transform=AddColumnTransform("b", required_column="a"),
            ),
            TransformStage(
                name="a",
                transform=AddColumnTransform("a"),
            ),
        ],
        execution_order=["a", "b"],
    )

    result = compiled.execute(pd.DataFrame({"seed": [1]}), TransformContext())

    assert history == ["a", "b"]
    assert list(result.data.columns) == ["seed", "a", "b"]


def test_transform_pipeline_accepts_injected_observability(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Span:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            del exc_type, exc, tb
            return None

        def set_attribute(self, name: str, value: object) -> None:
            del name, value

    class _Tracer:
        def __init__(self) -> None:
            self.names: list[str] = []

        def start_as_current_span(
            self,
            name: str,
            attributes: dict[str, object] | None = None,
        ):
            del attributes
            self.names.append(name)
            return _Span()

    class _Metrics:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def record_fabric_lineage_graph(
            self,
            *,
            graph_id: str,
            node_count: int,
            edge_count: int,
        ) -> None:
            self.calls.append(
                {
                    "graph_id": graph_id,
                    "node_count": node_count,
                    "edge_count": edge_count,
                }
            )

    class _Tracker:
        def __init__(self) -> None:
            self.graph = type(
                "_Graph",
                (),
                {
                    "graph_id": "graph.injected",
                    "entities": [1, 2],
                    "activities": [1],
                    "agents": [1],
                    "edges": [1, 2, 3],
                },
            )()

        def record_transform_stage(self, **kwargs: object) -> None:
            del kwargs

    monkeypatch.setattr(
        "polisyos.fabric.connectors.transform.pipeline._default_tracer",
        lambda: (_ for _ in ()).throw(
            AssertionError("global tracer lookup should not run when tracer is injected")
        ),
    )
    monkeypatch.setattr(
        "polisyos.fabric.connectors.transform.pipeline._default_metrics",
        lambda: (_ for _ in ()).throw(
            AssertionError("global metrics lookup should not run when metrics are injected")
        ),
    )
    monkeypatch.setattr(
        "polisyos.fabric.connectors.transform._common._default_metrics",
        lambda: (_ for _ in ()).throw(
            AssertionError("global metrics lookup should not run when lineage metrics are injected")
        ),
    )

    tracer = _Tracer()
    metrics = _Metrics()
    pipeline = TransformPipeline(
        tracer=tracer,
        metrics=metrics,
    ).normalize(field_mappings={"A": "a"})

    result = pipeline.apply(
        pd.DataFrame({"A": [1, 2]}),
        TransformContext(metadata={"lineage_tracker": _Tracker(), "metrics": metrics}),
    )

    assert list(result.data.columns) == ["a"]
    assert tracer.names
    assert metrics.calls


def test_cycle_detection() -> None:
    pipeline = TransformPipeline()
    pipeline.normalize(field_mappings={"A": "a"})
    pipeline.impute_missing(strategy="linear")

    # Inject cycle (A -> B and B -> A)
    pipeline._graph.add_edge(pipeline._stages[1].name, pipeline._stages[0].name)

    with pytest.raises(TransformError, match="contains cycles"):
        pipeline.compile()


def test_lineage_tree() -> None:
    data = pd.DataFrame({"A": [1, 2, 3], "B": [1.0, None, 3.0]})
    pipeline = (
        TransformPipeline()
        .normalize(field_mappings={"A": "a"})
        .impute_missing(strategy="linear")
        .validate(rules=[CompletenessRule("a")])
    )

    result = pipeline.apply(data, TransformContext())

    assert result.lineage.stage_name == "pipeline"
    assert len(result.lineage.parent_lineages) == 3


def test_warning_propagation_from_apply() -> None:
    data = pd.DataFrame({"value": [1.0, None, None, None, 5.0]})
    pipeline = TransformPipeline().impute_missing(
        strategy="linear",
        max_missing_pct=0.2,
    )
    result = pipeline.apply(data, TransformContext())
    assert any("missing" in warning for warning in result.warnings)


def test_harmonizer_preserves_missing_values_without_nan_string() -> None:
    data = pd.DataFrame({"country": ["US", None, float("nan"), "XX"]})
    transform = CodeHarmonizationTransform(
        dimension="country",
        target_codelist="iso3",
        mapping={"US": "USA", "nan": "SHOULD_NOT_APPEAR"},
    )

    result, _lineage, warnings = transform.apply(data, TransformContext())

    assert result["country"].tolist()[0] == "USA"
    assert pd.isna(result["country"].iloc[1])
    assert pd.isna(result["country"].iloc[2])
    assert result["country"].iloc[3] == "XX"
    assert warnings


def test_harmonizer_with_empty_mapping_warns_and_skips() -> None:
    data = pd.DataFrame({"country": ["US", "DE"]})
    transform = CodeHarmonizationTransform(
        dimension="country",
        target_codelist="iso3",
        mapping={},
    )

    result, _lineage, warnings = transform.apply(data, TransformContext())

    assert result.equals(data)
    assert any("skipped" in warning for warning in warnings)


def test_harmonizer_strict_mode_rejects_empty_mapping() -> None:
    with pytest.raises(ValueError, match="non-empty mapping"):
        CodeHarmonizationTransform(
            dimension="country",
            target_codelist="iso3",
            mapping={},
            strict=True,
        )


def test_validation_transform_with_empty_rules_warns_and_skips() -> None:
    transform = ValidationTransform(rules=[], strict=False)

    result, _lineage, warnings = transform.apply(
        pd.DataFrame({"value": [1, 2]}),
        TransformContext(),
    )

    assert list(result["value"]) == [1, 2]
    assert any("skipped" in warning for warning in warnings)


def test_validation_transform_strict_mode_rejects_empty_rules() -> None:
    with pytest.raises(ValueError, match="at least one rule"):
        ValidationTransform(rules=[], strict=True)


def test_all_nan_mean_imputation_is_validation_outcome() -> None:
    transform = ImputationTransform(
        strategy=ImputationStrategy.MEAN,
        target_fields=["value"],
    )

    with pytest.raises(TransformError, match="at least one finite value"):
        transform.apply(
            pd.DataFrame({"value": [float("nan"), None]}),
            TransformContext(),
        )


def test_transform_context_snapshots_are_immutable() -> None:
    context = TransformContext(
        evidence_refs=["e1", "e2"],
        metadata={"dataset": "sample", "nested": {"key": "value"}},
    )

    assert context.evidence_refs == ("e1", "e2")

    with pytest.raises(TypeError):
        context.metadata["dataset"] = "mutated"  # type: ignore[index]

    with pytest.raises(TypeError):
        context.metadata["nested"]["key"] = "mutated"  # type: ignore[index]


def test_normalization_drop_unmapped_preserves_source_column_order() -> None:
    transform = (
        TransformPipeline()
        .normalize(
            field_mappings={"A": "a", "B": "b"},
            drop_unmapped=True,
            cast_to_schema=False,
        )
        .compile()
        .stages[0]
        .transform
    )
    data = pd.DataFrame({"B": [1], "A": [2], "C": [3]})

    result, _lineage, _warnings = transform.apply(data, TransformContext())

    assert list(result.columns) == ["b", "a"]


def test_aggregation_transform_does_not_mutate_inferred_temporal_context(
    sample_schema_daily: DataSchema,
) -> None:
    transform = AggregationTransform(
        group_by=["date"],
        aggregations={"inventory": "sum"},
    )
    data = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=3, freq="D"),
            "inventory": [100, 100, 100],
        }
    )

    result, _lineage, _warnings = transform.apply(
        data,
        TransformContext(source_schema=sample_schema_daily),
    )

    assert dict(transform.temporal_context) == {}
    assert result["inventory"].iloc[0] == 100


def test_stock_sum_over_time_corrected(sample_schema_daily: DataSchema) -> None:
    data = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=31, freq="D"),
            "inventory": [1000] * 31,
            "sales": [10] * 31,
        }
    )

    pipeline = TransformPipeline().aggregate(
        by=[pd.Grouper(key="date", freq="MS")],
        aggregations={"inventory": "sum", "sales": "sum"},
        temporal_context={"inventory": TemporalType.STOCK, "sales": TemporalType.FLOW},
    )

    result = pipeline.apply(data, TransformContext(source_schema=sample_schema_daily))

    # Inventory should NOT be summed across time
    inv = result.data["inventory"].iloc[0]
    assert inv == 1000
    assert any("inventory" in warning for warning in result.warnings)


def test_stock_sum_across_entities_allowed(sample_schema_daily: DataSchema) -> None:
    data = pd.DataFrame(
        {
            "date": ["2024-01-01"] * 2 + ["2024-01-02"] * 2,
            "store_id": ["A", "B", "A", "B"],
            "inventory": [100, 200, 150, 250],
            "sales": [1, 2, 3, 4],
        }
    )

    pipeline = TransformPipeline().aggregate(
        by=["date"],
        aggregations={"inventory": "sum"},
        temporal_context={"inventory": TemporalType.STOCK},
    )

    result = pipeline.apply(data, TransformContext(source_schema=sample_schema_daily))
    # Sum across entities (stores) for the same date is allowed
    assert result.data["inventory"].iloc[0] == 300


def test_non_additive_sum_corrected() -> None:
    schema = DataSchema(
        schema_id="test.nonadd",
        version=SchemaVersion(1, 0, 0),
        fields=(
            FieldSpec(
                name="date",
                data_type=SchemaType.DATETIME,
            ),
            FieldSpec(
                name="price_index",
                data_type=SchemaType.FLOAT64,
                additivity=Additivity.NON_ADDITIVE,
            ),
        ),
        primary_key=("date",),
        time_dimension="date",
        time_granularity=TimeGranularity.DAILY,
    )

    data = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=5, freq="D"),
            "price_index": [1.0, 1.1, 1.2, 1.1, 1.0],
        }
    )

    pipeline = TransformPipeline().aggregate(
        by=["date"],
        aggregations={"price_index": "sum"},
    )

    result = pipeline.apply(data, TransformContext(source_schema=schema))
    assert any("non-additive" in warning for warning in result.warnings)


if HYPOTHESIS_AVAILABLE:

    @settings(
        max_examples=150,
        suppress_health_check=[HealthCheck.too_slow],
        deadline=None,
    )
    @given(
        data=st.data(),
        n_rows=st.integers(min_value=10, max_value=200),
    )
    def test_aggregation_never_increases_row_count(data: st.DataObject, n_rows: int) -> None:
        groups = data.draw(
            st.lists(
                st.integers(min_value=0, max_value=10),
                min_size=n_rows,
                max_size=n_rows,
            )
        )
        values = data.draw(
            st.lists(
                st.floats(
                    min_value=-1e6,
                    max_value=1e6,
                    allow_nan=False,
                    allow_infinity=False,
                ),
                min_size=n_rows,
                max_size=n_rows,
            )
        )

        df = pd.DataFrame({"group": groups, "value": values})

        pipeline = TransformPipeline().aggregate(
            by=["group"],
            aggregations={"value": "sum"},
        )

        result = pipeline.apply(df, TransformContext())
        assert len(result.data) <= n_rows
else:

    def test_aggregation_never_increases_row_count() -> None:  # pragma: no cover
        pytest.skip("hypothesis not installed")
