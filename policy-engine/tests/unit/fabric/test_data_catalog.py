"""
Tests for the Data Contract catalog system.

Covers:
- Contract validation and serialization
- MetricBinding hash integrity
- MetricSearcher disambiguation logic
- DataContractRegistry loading and validation
- Bootstrap tool type mapping
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.fabric.catalog.binding import DataContractSchemaBinding, MetricBinding
from polisyos.fabric.catalog.contract import (
    DataContract,
    DataContractCollection,
    DataType,
    Granularity,
    PIITier,
)
from polisyos.fabric.catalog.registry import (
    ContractHashMismatchError,
    ContractNotFoundError,
    DataContractRegistry,
)
from polisyos.fabric.catalog.resolver_fast_lane import FastLaneResolver
from polisyos.fabric.catalog.search import MetricSearcher, SearchResponse
from polisyos.fabric.catalog.semantic import (
    SemanticEvaluationBenchmarkPack,
    SemanticEvaluationCase,
)
from polisyos.fabric.catalog.source_bindings import MetricSourceMapping
from polisyos.fabric.connectors.contracts.schema import (
    DataSchema,
    FieldSpec,
    SchemaType,
    SchemaVersion,
)

# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def sample_contracts() -> list[DataContract]:
    """Create a set of sample contracts for testing."""
    return [
        DataContract(
            metric_id="us.macro.gdp_nominal",
            display_name="Nominal GDP",
            description="Gross Domestic Product in current USD",
            dtype=DataType.FLOAT,
            unit="billion_usd",
            granularity=Granularity.QUARTERLY,
            source_system="simulation.duckdb",
            source_table="macro_history",
            source_column="gdp",
            pii_tier=PIITier.NONE,
            aliases=["gdp", "gross domestic product", "nominal gdp"],
            tags=["macro", "economy"],
        ),
        DataContract(
            metric_id="us.macro.gdp_real",
            display_name="Real GDP",
            description="Gross Domestic Product adjusted for inflation",
            dtype=DataType.FLOAT,
            unit="billion_usd_2020",
            granularity=Granularity.QUARTERLY,
            source_system="simulation.duckdb",
            source_table="macro_history",
            source_column="gdp_real",
            pii_tier=PIITier.NONE,
            aliases=["real gdp", "gdp constant"],
            tags=["macro", "economy"],
        ),
        DataContract(
            metric_id="us.macro.unemployment_rate",
            display_name="Unemployment Rate",
            description="Percentage of labor force without employment",
            dtype=DataType.FLOAT,
            unit="ratio",
            granularity=Granularity.MONTHLY,
            valid_range=(0.0, 1.0),
            source_system="simulation.duckdb",
            source_table="macro_history",
            source_column="unemployment_rate",
            pii_tier=PIITier.NONE,
            aliases=["unemployment", "jobless rate"],
            tags=["macro", "labor"],
        ),
        DataContract(
            metric_id="agent.income.salary",
            display_name="Agent Salary",
            description="Individual agent salary",
            dtype=DataType.FLOAT,
            unit="usd",
            granularity=Granularity.AGENT,
            source_system="simulation.duckdb",
            source_table="agents_snapshot",
            source_column="income",
            pii_tier=PIITier.LOW,
            aliases=["salary", "wage", "income"],
            tags=["agent", "income"],
        ),
        DataContract(
            metric_id="deprecated.old_metric",
            display_name="Old Metric (Deprecated)",
            description="This metric is deprecated",
            dtype=DataType.FLOAT,
            source_system="legacy.duckdb",
            pii_tier=PIITier.NONE,
            deprecated=True,
            superseded_by="us.macro.gdp_nominal",
        ),
    ]


@pytest.fixture
def contracts_file(sample_contracts: list[DataContract], tmp_path: Path) -> Path:
    """Create a temporary contracts JSON file."""
    collection = DataContractCollection(
        schema_version="1.0",
        contracts=sample_contracts,
    )

    contracts_path = tmp_path / "data_contracts.json"
    contracts_path.write_text(collection.model_dump_json(indent=2))

    return tmp_path


@pytest.fixture
def semantic_benchmark_path() -> Path:
    return Path(__file__).resolve().parents[2] / "_data" / "fabric" / "semantic_benchmark.json"


# =============================================================================
# Contract Validation Tests
# =============================================================================


class TestDataContract:
    """Tests for DataContract model validation."""

    def test_valid_contract_creation(self) -> None:
        """Test creating a valid contract."""
        contract = DataContract(
            metric_id="test.metric.value",
            display_name="Test Metric",
            description="A test metric for validation",
            dtype=DataType.FLOAT,
            source_system="test.duckdb",
        )

        assert contract.metric_id == "test.metric.value"
        assert contract.dtype == DataType.FLOAT
        assert contract.pii_tier == PIITier.NONE

    def test_invalid_metric_id_rejected(self) -> None:
        """Test that invalid metric_ids are rejected."""
        with pytest.raises(ValueError, match="pattern"):
            DataContract(
                metric_id="Invalid-ID",
                display_name="Test",
                description="Test",
                dtype=DataType.INT,
                source_system="test.duckdb",
            )

    def test_aliases_normalized_to_lowercase(self) -> None:
        """Test that aliases are normalized to lowercase."""
        contract = DataContract(
            metric_id="test.metric",
            display_name="Test",
            description="Test",
            dtype=DataType.STRING,
            source_system="test.duckdb",
            aliases=["GDP", "Gross Product", "  padded  "],
        )

        assert contract.aliases == ["gdp", "gross product", "padded"]

    def test_valid_range_validation(self) -> None:
        """Test that valid_range min <= max."""
        with pytest.raises(ValueError, match="min.*max"):
            DataContract(
                metric_id="test.metric",
                display_name="Test",
                description="Test",
                dtype=DataType.FLOAT,
                source_system="test.duckdb",
                valid_range=(100.0, 0.0),
            )

        with pytest.raises(ValueError, match="finite"):
            DataContract(
                metric_id="test.metric",
                display_name="Test",
                description="Test",
                dtype=DataType.FLOAT,
                source_system="test.duckdb",
                valid_range=(0.0, float("inf")),
            )

    def test_units_normalized_like_schema_fields(self) -> None:
        contract = DataContract(
            metric_id="test.metric",
            display_name="Test",
            description="Test",
            dtype=DataType.FLOAT,
            unit="USD / Person",
            source_system="test.duckdb",
        )

        assert contract.unit == "usd_per_person"

    def test_contract_immutability(self) -> None:
        """Test that contracts are frozen (immutable)."""
        contract = DataContract(
            metric_id="test.metric",
            display_name="Test",
            description="Test",
            dtype=DataType.INT,
            source_system="test.duckdb",
        )

        with pytest.raises(Exception):
            contract.metric_id = "changed"


class TestDataContractCollection:
    """Tests for DataContractCollection validation."""

    def test_duplicate_metric_ids_rejected(self, sample_contracts: list[DataContract]) -> None:
        """Test that duplicate metric_ids are rejected."""
        duplicate = DataContract(
            metric_id=sample_contracts[0].metric_id,
            display_name="Duplicate",
            description="Duplicate metric",
            dtype=DataType.INT,
            source_system="test.duckdb",
        )

        with pytest.raises(ValueError, match="Duplicate"):
            DataContractCollection(contracts=[*sample_contracts, duplicate])


# =============================================================================
# Binding Tests
# =============================================================================


class TestMetricBinding:
    """Tests for MetricBinding hash integrity."""

    def test_binding_from_contract(self, sample_contracts: list[DataContract]) -> None:
        """Test creating a binding from a contract."""
        contract = sample_contracts[0]
        binding = MetricBinding.from_contract(contract)

        assert binding.metric_id == contract.metric_id
        assert binding.dtype == contract.dtype.value
        assert binding.unit == contract.unit
        assert len(binding.contract_hash) == 16

    def test_binding_hash_changes_with_contract(self) -> None:
        """Test that changing a contract changes the binding hash."""
        contract_v1 = DataContract(
            metric_id="test.metric",
            display_name="Test V1",
            description="Version 1",
            dtype=DataType.FLOAT,
            source_system="test.duckdb",
        )

        contract_v2 = DataContract(
            metric_id="test.metric",
            display_name="Test V2",
            description="Version 2",
            dtype=DataType.FLOAT,
            source_system="test.duckdb",
        )

        binding_v1 = MetricBinding.from_contract(contract_v1)
        binding_v2 = MetricBinding.from_contract(contract_v2)

        assert binding_v1.contract_hash != binding_v2.contract_hash

    def test_binding_hash_stable_for_same_contract(
        self, sample_contracts: list[DataContract]
    ) -> None:
        """Test that the same contract always produces the same hash."""
        contract = sample_contracts[0]

        binding1 = MetricBinding.from_contract(contract)
        binding2 = MetricBinding.from_contract(contract)

        assert binding1.contract_hash == binding2.contract_hash

    def test_binding_is_immutable(self, sample_contracts: list[DataContract]) -> None:
        """Test that bindings are frozen."""
        binding = MetricBinding.from_contract(sample_contracts[0])

        with pytest.raises(Exception):
            binding.metric_id = "changed"

    def test_binding_serialization(self, sample_contracts: list[DataContract]) -> None:
        """Test binding to/from dict serialization."""
        binding = MetricBinding.from_contract(sample_contracts[0])

        data = binding.to_dict()
        restored = MetricBinding.from_dict(data)

        assert restored == binding


class TestDataContractSchemaBinding:
    def test_nested_contract_binds_and_round_trips_as_a_typed_model(
        self, sample_contracts: list[DataContract]
    ) -> None:
        contract = sample_contracts[0]
        schema = DataSchema(
            schema_id="test.metric_binding",
            version=SchemaVersion(1, 0, 0),
            fields=(FieldSpec(name="gdp", data_type=SchemaType.FLOAT64),),
        )

        binding = DataContractSchemaBinding.bind(contract, schema, "gdp")
        restored = DataContractSchemaBinding.model_validate(binding.model_dump(mode="python"))

        assert binding.schema_type == SchemaType.FLOAT64.value
        assert binding.effective_unit_id == contract.unit
        assert isinstance(restored.contract, DataContract)
        assert restored.contract == contract

    def test_nested_contract_rejects_unknown_fields(
        self, sample_contracts: list[DataContract]
    ) -> None:
        contract = sample_contracts[0]
        schema = DataSchema(
            schema_id="test.metric_binding",
            version=SchemaVersion(1, 0, 0),
            fields=(FieldSpec(name="gdp", data_type=SchemaType.FLOAT64),),
        )
        payload = DataContractSchemaBinding.bind(contract, schema, "gdp").model_dump(mode="python")
        payload["contract"]["unexpected_contract_field"] = "not-declared"

        with pytest.raises(ValidationError):
            DataContractSchemaBinding.model_validate(payload)


# =============================================================================
# Registry Tests
# =============================================================================


class TestDataContractRegistry:
    """Tests for DataContractRegistry loading and validation."""

    def test_registry_loads_contracts(self, contracts_file: Path) -> None:
        """Test that registry loads contracts from file."""
        registry = DataContractRegistry(contracts_file)

        assert len(registry) == 5
        assert "us.macro.gdp_nominal" in registry

    def test_registry_get_contract(self, contracts_file: Path) -> None:
        """Test getting a contract by ID."""
        registry = DataContractRegistry(contracts_file)

        contract = registry.get("us.macro.gdp_nominal")
        assert contract.display_name == "Nominal GDP"

    def test_registry_get_missing_raises(self, contracts_file: Path) -> None:
        """Test that getting a missing contract raises."""
        registry = DataContractRegistry(contracts_file)

        with pytest.raises(ContractNotFoundError):
            registry.get("nonexistent.metric")

    def test_registry_validate_binding_success(self, contracts_file: Path) -> None:
        """Test validating a binding that matches."""
        registry = DataContractRegistry(contracts_file)

        binding = registry.get_binding("us.macro.gdp_nominal")
        contract = registry.validate_binding(binding)

        assert contract.metric_id == binding.metric_id

    def test_registry_validate_binding_mismatch(self, contracts_file: Path) -> None:
        """Test that changed contracts fail validation."""
        registry = DataContractRegistry(contracts_file)
        binding = registry.get_binding("us.macro.gdp_nominal")

        contracts_path = contracts_file / "data_contracts.json"
        data = json.loads(contracts_path.read_text())
        data["contracts"][0]["description"] = "CHANGED DESCRIPTION"
        contracts_path.write_text(json.dumps(data))

        registry2 = DataContractRegistry(contracts_file)

        with pytest.raises(ContractHashMismatchError):
            registry2.validate_binding(binding)

    def test_registry_missing_file_warning(self, tmp_path: Path) -> None:
        """Test that missing contracts file produces warning, not error."""
        registry = DataContractRegistry(tmp_path)

        assert len(registry) == 0


# =============================================================================
# Search Tests
# =============================================================================


class TestMetricSearcher:
    """Tests for MetricSearcher disambiguation logic."""

    def test_exact_alias_match(self, sample_contracts: list[DataContract]) -> None:
        """Test that exact alias match returns confidence 1.0."""
        searcher = MetricSearcher(sample_contracts)

        response = searcher.search("gdp")

        assert not response.needs_disambiguation
        assert response.best_match is not None
        assert response.best_match.confidence == 1.0

    def test_unique_alias_declares_its_exact_alias_coverage_scope(
        self, sample_contracts: list[DataContract]
    ) -> None:
        """An exact alias hit does not imply semantic-search coverage."""
        searcher = MetricSearcher(sample_contracts)
        response = searcher.search("gdp")

        assert response.best_match is not None
        assert response.best_match.contract.metric_id == "us.macro.gdp_nominal"
        assert response.coverage_scope == "exact_alias"
        assert response.search_reach == "complete"
        assert response.matching_candidates == 1
        assert any(
            result.metric_id == "us.macro.gdp_real"
            for result in searcher.semantic_index.search("gdp", limit=10)
        )

    def test_ambiguous_query_needs_disambiguation(
        self, sample_contracts: list[DataContract]
    ) -> None:
        """Test that ambiguous queries flag disambiguation."""
        searcher = MetricSearcher(sample_contracts, threshold=0.7)

        response = searcher.search("gdp real nominal")

        assert response.needs_disambiguation
        assert len(response.results) >= 2

    @pytest.mark.parametrize("max_results", [1, 5])
    def test_result_limit_preserves_search_resolution(
        self, sample_contracts: list[DataContract], max_results: int
    ) -> None:
        nominal, real, unemployment = sample_contracts[:3]
        real = real.model_copy(update={"aliases": [*real.aliases, "gdp"]})
        searcher = MetricSearcher([real, nominal, unemployment], max_results=max_results)

        response = searcher.search("gdp")
        assert response.needs_disambiguation
        assert [result.contract.metric_id for result in response.results] == [
            nominal.metric_id,
            real.metric_id,
        ][:max_results]
        assert all(result.confidence == 1.0 for result in response.results)
        with pytest.raises(ValueError, match="Ambiguous query"):
            searcher.resolve("gdp")

        assert searcher.search("gdp real nominal").needs_disambiguation
        assert searcher.search("product").needs_disambiguation
        assert searcher.resolve("unemployment").metric_id == unemployment.metric_id
        empty = searcher.search("nonexistent_metric_xyz")
        assert empty.needs_disambiguation and not empty.results

    def test_small_display_limit_keeps_the_semantic_contender_basis(
        self, sample_contracts: list[DataContract]
    ) -> None:
        query = "field canoe saffron compass"
        template = sample_contracts[0]
        contracts = [
            template.model_copy(
                update={
                    "metric_id": f"{template.metric_id}_{index}",
                    "description": f"{template.description} {query}",
                }
            )
            for index in range(6)
        ]
        full = MetricSearcher(contracts).search(query)
        limited = MetricSearcher(contracts, max_results=1).search(query)

        assert full.needs_disambiguation and limited.needs_disambiguation
        assert full.best_match is not None and limited.best_match is not None
        assert full.best_match.route == limited.best_match.route == "semantic"
        assert full.best_match.contract.metric_id == limited.best_match.contract.metric_id
        assert len(full.results) == 5 and len(limited.results) == 1
        assert full.plan_steps == limited.plan_steps
        assert full.plan_steps[1]["candidate_count"] == len(contracts)

    def test_semantic_search_pages_reach_matches_after_the_first_page(
        self,
        sample_contracts: list[DataContract],
    ) -> None:
        query = "field canoe saffron compass"
        template = sample_contracts[0]
        common = [
            template.model_copy(
                update={
                    "metric_id": f"catalog.metric_{index:02d}",
                    "display_name": "Common catalog indicator",
                    "description": query,
                    "aliases": [f"catalog alias {index:02d}"],
                    "tags": [],
                }
            )
            for index in range(20)
        ]
        late_metric_id = "catalog.metric_late"
        late = template.model_copy(
            update={
                "metric_id": late_metric_id,
                "display_name": "Common catalog indicator",
                "description": query + " " + " ".join(f"distinctive{index}" for index in range(50)),
                "aliases": ["catalog alias late"],
                "tags": [],
            }
        )
        searcher = MetricSearcher([*common, late], max_results=5)

        first = searcher.search(query)

        assert first.search_reach == "complete"
        assert first.results_reach == "partial"
        assert first.total_candidates == 21
        assert first.matching_candidates == 21
        assert first.next_cursor is not None
        assert first.plan_steps[1]["candidate_count"] == 21
        assert late_metric_id not in {item.contract.metric_id for item in first.results}

        metric_ids = [item.contract.metric_id for item in first.results]
        response = first
        while response.next_cursor is not None:
            response = searcher.search(query, cursor=response.next_cursor)
            metric_ids.extend(item.contract.metric_id for item in response.results)
            assert response.search_reach == "complete"
            assert response.matching_candidates == 21

        assert len(metric_ids) == 21
        assert len(set(metric_ids)) == 21
        assert late_metric_id in metric_ids
        assert response.page_offset == 20
        assert response.results_reach == "partial"
        assert response.next_cursor is None
        full_result = searcher.search(query, limit=50)
        assert full_result.page_offset == 0
        assert full_result.next_cursor is None
        assert full_result.results_reach == "complete"
        assert full_result.matching_candidates == 21

        resolver = FastLaneResolver.__new__(FastLaneResolver)
        resolver._searcher = searcher
        resolver._contracts = {}
        resolver._bindings = type(
            "EmptyBindingRegistry", (), {"list_metric_ids": lambda self: []}
        )()
        _, first_candidates, needs_clarification, first_page = resolver._resolve_metric_candidates(
            query
        )
        assert first_page is not None
        assert needs_clarification
        assert first_page.next_cursor == first.next_cursor
        assert first_candidates[0].metadata["catalog_search"]["next_cursor"] == first.next_cursor
        _, second_candidates, second_needs_clarification, second_page = (
            resolver._resolve_metric_candidates(query, cursor=first.next_cursor)
        )
        assert second_page is not None
        assert second_needs_clarification
        assert second_page.page_offset == 5
        assert second_page.results_reach == "partial"
        assert second_candidates[0].metadata["catalog_search"]["page_offset"] == 5
        assert second_candidates[0].metadata["catalog_search"]["results_reach"] == "partial"

        with pytest.raises(ValueError, match="metric_search_suffix_cannot_be_complete"):
            SearchResponse(
                results=[],
                needs_disambiguation=True,
                query=query,
                search_reach="complete",
                results_reach="complete",
                page_offset=1,
            )
        with pytest.raises(
            ValueError,
            match="incomplete_metric_search_cannot_have_complete_results",
        ):
            SearchResponse(
                results=[],
                needs_disambiguation=True,
                query=query,
                search_reach="unknown",
                results_reach="complete",
            )

    def test_search_cursor_is_bound_to_query_catalog_and_page_size(
        self,
        sample_contracts: list[DataContract],
    ) -> None:
        template = sample_contracts[0]
        contracts = [
            template.model_copy(
                update={
                    "metric_id": f"catalog.metric_{index:02d}",
                    "display_name": "Shared indicator",
                    "description": "field canoe saffron compass",
                    "aliases": [f"catalog alias {index:02d}"],
                    "tags": [],
                }
            )
            for index in range(6)
        ]
        searcher = MetricSearcher(contracts, max_results=2)
        first = searcher.search("field canoe saffron compass")
        assert first.next_cursor is not None

        with pytest.raises(ValueError, match="cursor_query_changed"):
            searcher.search("different query", cursor=first.next_cursor)
        with pytest.raises(ValueError, match="cursor_page_size_changed"):
            searcher.search("field canoe saffron compass", limit=3, cursor=first.next_cursor)

        cursor_payload = json.loads(
            base64.urlsafe_b64decode(first.next_cursor + "=" * (-len(first.next_cursor) % 4))
        )
        cursor_payload["offset"] += 1
        tampered_cursor = (
            base64.urlsafe_b64encode(
                json.dumps(cursor_payload, sort_keys=True, separators=(",", ":")).encode()
            )
            .decode()
            .rstrip("=")
        )
        with pytest.raises(ValueError, match="cursor_offset_mismatch"):
            searcher.search("field canoe saffron compass", cursor=tampered_cursor)

        changed = contracts[0].model_copy(update={"description": "changed catalog revision"})
        searcher.refresh_semantic_index([changed, *contracts[1:]])
        with pytest.raises(ValueError, match="cursor_catalog_changed"):
            searcher.search("field canoe saffron compass", cursor=first.next_cursor)

    def test_empty_catalog_search_has_unknown_reach(self) -> None:
        response = MetricSearcher([]).search("unemployment")

        assert response.needs_disambiguation
        assert response.search_reach == "unknown"
        assert response.results_reach == "unknown"
        assert response.matching_candidates is None

    def test_pagination_uses_rank_order_for_exact_aliases(
        self,
        sample_contracts: list[DataContract],
    ) -> None:
        template = sample_contracts[0]
        contracts = [
            template.model_copy(
                update={
                    "metric_id": f"catalog.metric_{metric_id}",
                    "display_name": f"Metric {metric_id}",
                    "description": "Unrelated catalog description.",
                    "aliases": ["shared exact indicator"],
                    "tags": [],
                }
            )
            for metric_id in ("z", "a", "b")
        ]
        searcher = MetricSearcher(contracts, max_results=1)

        first = searcher.search("shared exact indicator")
        assert first.results[0].contract.metric_id == "catalog.metric_a"
        assert first.next_cursor is not None

        second = searcher.search("shared exact indicator", cursor=first.next_cursor)
        assert second.page_offset == 1
        assert second.results[0].contract.metric_id == "catalog.metric_b"

    def test_pagination_uses_rank_order_for_fuzzy_and_semantic_hits(
        self,
        sample_contracts: list[DataContract],
    ) -> None:
        template = sample_contracts[0]
        lexical_contracts = [
            template.model_copy(
                update={
                    "metric_id": "catalog.lexical_a",
                    "display_name": "alpha beta delta epsilon",
                    "description": "Unrelated description.",
                    "aliases": [],
                    "tags": [],
                }
            ),
            template.model_copy(
                update={
                    "metric_id": "catalog.lexical_z",
                    "display_name": "alpha beta gamma delta",
                    "description": "Unrelated description.",
                    "aliases": [],
                    "tags": [],
                }
            ),
        ]
        lexical = MetricSearcher(lexical_contracts, max_results=1)
        first_lexical = lexical.search("alpha beta gamma")
        assert first_lexical.best_match is not None
        assert first_lexical.best_match.contract.metric_id == "catalog.lexical_z"
        assert first_lexical.next_cursor is not None
        second_lexical = lexical.search("alpha beta gamma", cursor=first_lexical.next_cursor)
        assert second_lexical.results[0].contract.metric_id == "catalog.lexical_a"

        query = "income wage access"
        semantic_contracts = [
            template.model_copy(
                update={
                    "metric_id": "catalog.semantic_a",
                    "display_name": "Metric A",
                    "description": "income",
                    "aliases": [],
                    "tags": [],
                }
            ),
            template.model_copy(
                update={
                    "metric_id": "catalog.semantic_z",
                    "display_name": "Metric Z",
                    "description": query,
                    "aliases": [],
                    "tags": [],
                }
            ),
            template.model_copy(
                update={
                    "metric_id": "catalog.semantic_m",
                    "display_name": "Metric M",
                    "description": query + " policy outcome",
                    "aliases": [],
                    "tags": [],
                }
            ),
        ]
        semantic = MetricSearcher(semantic_contracts, max_results=1)
        first_semantic = semantic.search(query)
        assert first_semantic.best_match is not None
        assert first_semantic.best_match.contract.metric_id == "catalog.semantic_z"
        assert first_semantic.next_cursor is not None
        second_semantic = semantic.search(query, cursor=first_semantic.next_cursor)
        assert second_semantic.results[0].contract.metric_id == "catalog.semantic_m"

    def test_ambiguous_query_uses_best_alias_per_metric(
        self, sample_contracts: list[DataContract]
    ) -> None:
        """Weak aliases encountered first should not suppress stronger matches later."""
        searcher = MetricSearcher(sample_contracts, threshold=0.7)
        searcher._alias_index = {
            "gdp": ["us.macro.gdp_nominal"],
            "us.macro.gdp_real": ["us.macro.gdp_real"],
            "nominal gdp": ["us.macro.gdp_nominal"],
            "real gdp": ["us.macro.gdp_real"],
        }

        response = searcher.search("gdp real nominal")

        assert response.needs_disambiguation
        confidences = {result.binding.metric_id: result.confidence for result in response.results}
        assert confidences["us.macro.gdp_nominal"] > 0.8
        assert confidences["us.macro.gdp_real"] > 0.6

    def test_no_results_needs_disambiguation(self, sample_contracts: list[DataContract]) -> None:
        """Test that no results flags disambiguation."""
        searcher = MetricSearcher(sample_contracts)

        response = searcher.search("nonexistent_metric_xyz")

        assert response.needs_disambiguation
        assert len(response.results) == 0

    def test_fuzzy_match_unemployment(self, sample_contracts: list[DataContract]) -> None:
        """Test fuzzy matching finds unemployment."""
        searcher = MetricSearcher(sample_contracts)

        response = searcher.search("unemployment")

        assert not response.needs_disambiguation
        assert response.best_match is not None
        assert response.best_match.binding.metric_id == "us.macro.unemployment_rate"

    def test_resolve_convenience_method(self, sample_contracts: list[DataContract]) -> None:
        """Test the resolve() convenience method."""
        searcher = MetricSearcher(sample_contracts)

        binding = searcher.resolve("unemployment")

        assert binding.metric_id == "us.macro.unemployment_rate"

    def test_resolve_ambiguous_raises(self, sample_contracts: list[DataContract]) -> None:
        """Test that resolve() raises on ambiguous queries."""
        searcher = MetricSearcher(sample_contracts, threshold=0.99)

        with pytest.raises(ValueError, match="Ambiguous"):
            searcher.resolve("product")

    def test_deprecated_result_present(self, sample_contracts: list[DataContract]) -> None:
        """Test that deprecated metrics are flagged in results."""
        searcher = MetricSearcher(sample_contracts)

        response = searcher.search("old_metric")

        assert len(response.results) > 0
        deprecated_result = [result for result in response.results if result.is_deprecated]
        assert len(deprecated_result) > 0

    def test_semantic_search_returns_explainable_candidate(
        self, sample_contracts: list[DataContract]
    ) -> None:
        searcher = MetricSearcher(
            sample_contracts,
            bindings=[
                MetricSourceMapping(
                    metric_id="us.macro.unemployment_rate",
                    connector_id="ilo.ilostat",
                    dataset_id="annual_unemployment",
                    aliases=["labour market status"],
                    tags=["labor", "employment"],
                    metadata={"schema_version": "2026-01", "capability_snapshot": "timeseries"},
                )
            ],
        )

        response = searcher.search("percentage of labor force without employment")

        assert response.best_match is not None
        assert response.best_match.binding.metric_id == "us.macro.unemployment_rate"
        assert response.best_match.route == "semantic"
        assert any("Semantic rank" in item for item in response.best_match.explanations)
        assert response.best_match.vector_metadata["embedding_model"] == "hashing-bow-v1"
        assert response.plan_steps[1]["route"] == "semantic"
        document = searcher.semantic_index.document("us.macro.unemployment_rate")
        assert document is not None
        enrichment = document.metadata["metadata_enrichment"]
        assert (
            "World Bank WDI" in enrichment["profile_display_names"]
            or enrichment["profile_display_names"] == []
        )

    def test_semantic_match_preserves_all_supporting_query_tokens(
        self, sample_contracts: list[DataContract]
    ) -> None:
        query = "cobalt violet amber copper silver indigo coral magenta teal azure scarlet jade"
        contract = sample_contracts[0].model_copy(
            update={"display_name": "Catalog measure", "description": query, "aliases": []}
        )
        searcher = MetricSearcher([contract])

        matches = searcher.semantic_index.search(query, min_score=0.0)

        assert len(matches) == 1
        assert set(matches[0].supporting_tokens) == set(query.split())

    def test_semantic_refresh_invalidates_on_contract_change(
        self, sample_contracts: list[DataContract]
    ) -> None:
        searcher = MetricSearcher(sample_contracts)
        before = searcher.semantic_index.document("us.macro.gdp_nominal")
        assert before is not None

        updated_contracts = [
            contract.model_copy(
                update={"description": "Gross domestic product from expenditure accounts"}
            )
            if contract.metric_id == "us.macro.gdp_nominal"
            else contract
            for contract in sample_contracts
        ]

        changed = searcher.refresh_semantic_index(updated_contracts)
        after = searcher.semantic_index.document("us.macro.gdp_nominal")

        assert "us.macro.gdp_nominal" in changed
        assert after is not None
        assert before.vector_metadata.fingerprint != after.vector_metadata.fingerprint

    def test_semantic_refresh_distinguishes_omitted_empty_and_replacement_bindings(
        self, sample_contracts: list[DataContract]
    ) -> None:
        metric_id = sample_contracts[0].metric_id
        original_query = "field canoe saffron compass"
        replacement_query = "specimen herbs lighthouse atlas"
        original = MetricSourceMapping(
            metric_id=metric_id,
            connector_id="worldbank.wdi",
            dataset_id="NY.GDP.MKTP.CD",
            aliases=[original_query],
        )
        replacement = original.model_copy(update={"aliases": [replacement_query]})
        searcher = MetricSearcher(sample_contracts, bindings=[original])

        before = searcher.semantic_index.document(metric_id)
        match = searcher.search(original_query).best_match
        assert before is not None and match is not None
        assert (match.contract.metric_id, match.route) == (metric_id, "semantic")
        assert searcher.refresh_semantic_index(sample_contracts) == []
        retained = searcher.semantic_index.document(metric_id)
        assert retained is not None
        assert retained.vector_metadata.fingerprint == before.vector_metadata.fingerprint
        assert searcher.search(original_query).best_match is not None

        assert searcher.refresh_semantic_index(sample_contracts, bindings=[]) == [metric_id]
        fresh = MetricSearcher(sample_contracts, bindings=[])
        cleared = searcher.semantic_index.document(metric_id)
        fresh_document = fresh.semantic_index.document(metric_id)
        assert cleared is not None and fresh_document is not None
        assert cleared.vector_metadata.fingerprint == fresh_document.vector_metadata.fingerprint
        assert searcher.search(original_query).results == fresh.search(original_query).results == []

        assert searcher.refresh_semantic_index(sample_contracts, bindings=[replacement]) == [
            metric_id
        ]
        assert not searcher.search(original_query).results
        updated = searcher.semantic_index.document(metric_id)
        fresh_replacement = MetricSearcher(sample_contracts, bindings=[replacement])
        fresh_document = fresh_replacement.semantic_index.document(metric_id)
        assert updated is not None and fresh_document is not None
        assert "lighthouse" in updated.tokens and "compass" not in updated.tokens
        assert updated.vector_metadata.fingerprint == fresh_document.vector_metadata.fingerprint
        assert (
            searcher.search(replacement_query).results
            == fresh_replacement.search(replacement_query).results
        )

    def test_semantic_refresh_invalidates_on_binding_metadata_change(
        self, sample_contracts: list[DataContract]
    ) -> None:
        bindings = [
            MetricSourceMapping(
                metric_id="us.macro.gdp_nominal",
                connector_id="worldbank.wdi",
                dataset_id="NY.GDP.MKTP.CD",
                profile_id="worldbank_wdi",
                metadata={"schema_version": "2026-01", "capability_snapshot": "api_grouped"},
            )
        ]
        searcher = MetricSearcher(sample_contracts, bindings=bindings)
        before = searcher.semantic_index.document("us.macro.gdp_nominal")
        assert before is not None

        changed = searcher.refresh_semantic_index(
            sample_contracts,
            bindings=[
                bindings[0].model_copy(
                    update={
                        "metadata": {
                            "schema_version": "2026-02",
                            "capability_snapshot": "bulk_file",
                            "schema_description": "national accounts quarterly output",
                        }
                    }
                )
            ],
        )
        after = searcher.semantic_index.document("us.macro.gdp_nominal")

        assert "us.macro.gdp_nominal" in changed
        assert after is not None
        assert before.vector_metadata.fingerprint != after.vector_metadata.fingerprint
        enrichment = after.metadata["metadata_enrichment"]
        assert "schema_description" in enrichment["binding_metadata_keys"]
        assert "bulk_file" in enrichment["binding_metadata_values"]

    def test_semantic_document_enrichment_includes_profile_capabilities(
        self, sample_contracts: list[DataContract]
    ) -> None:
        searcher = MetricSearcher(
            sample_contracts,
            bindings=[
                MetricSourceMapping(
                    metric_id="us.macro.gdp_nominal",
                    connector_id="worldbank.wdi",
                    dataset_id="NY.GDP.MKTP.CD",
                    profile_id="worldbank_wdi",
                    metadata={
                        "schema_description": "world development indicators national accounts",
                        "docs_excerpt": "official World Bank documentation for GDP indicators",
                    },
                )
            ],
        )

        document = searcher.semantic_index.document("us.macro.gdp_nominal")

        assert document is not None
        assert "World Development Indicators" in document.text
        enrichment = document.metadata["metadata_enrichment"]
        assert "World Bank WDI" in enrichment["profile_display_names"]
        assert "worldbank_wdi" in enrichment["profile_capabilities"]
        assert "worldbank" in " ".join(enrichment["profile_capabilities"]["worldbank_wdi"]).lower()

    @pytest.mark.parametrize(
        ("query", "expected_metric_id"),
        [
            ("percentage of labor force without employment", "us.macro.unemployment_rate"),
            ("gross domestic product adjusted for inflation", "us.macro.gdp_real"),
            ("individual wage income", "agent.income.salary"),
            ("current usd gross domestic product", "us.macro.gdp_nominal"),
            ("monthly labor market unemployment", "us.macro.unemployment_rate"),
        ],
    )
    def test_semantic_relevance_eval_set(
        self,
        sample_contracts: list[DataContract],
        query: str,
        expected_metric_id: str,
    ) -> None:
        searcher = MetricSearcher(sample_contracts)

        response = searcher.search(query)

        assert response.best_match is not None
        assert response.best_match.binding.metric_id == expected_metric_id

    def test_semantic_evaluation_harness_reports_false_positive_budget(
        self, sample_contracts: list[DataContract]
    ) -> None:
        searcher = MetricSearcher(
            sample_contracts,
            bindings=[
                MetricSourceMapping(
                    metric_id="us.macro.gdp_nominal",
                    connector_id="worldbank.wdi",
                    dataset_id="NY.GDP.MKTP.CD",
                    profile_id="worldbank_wdi",
                    metadata={"schema_description": "world development indicators gdp output"},
                )
            ],
        )

        report = searcher.semantic_index.evaluate(
            [
                SemanticEvaluationCase(
                    query="gross domestic product in current usd",
                    expected_metric_id="us.macro.gdp_nominal",
                    max_rank=2,
                ),
                SemanticEvaluationCase(
                    query="inflation adjusted gross domestic product",
                    expected_metric_id="us.macro.gdp_real",
                ),
                SemanticEvaluationCase(
                    query="labor force without work share",
                    expected_metric_id="us.macro.unemployment_rate",
                ),
                SemanticEvaluationCase(
                    query="agent level wage income",
                    expected_metric_id="agent.income.salary",
                ),
                SemanticEvaluationCase(
                    query="galactic warp drive dilithium",
                    expected_metric_id=None,
                    max_false_positive_score=0.15,
                ),
            ]
        )

        assert report.passed is True
        assert report.passed_cases == 5
        false_positive_case = report.outcomes[-1]
        assert (
            false_positive_case.matched_metric_id is None
            or false_positive_case.matched_score <= 0.15
        )

    def test_semantic_benchmark_pack_fixture_meets_thresholds(
        self,
        sample_contracts: list[DataContract],
        semantic_benchmark_path: Path,
    ) -> None:
        benchmark = SemanticEvaluationBenchmarkPack.from_path(semantic_benchmark_path)
        searcher = MetricSearcher(
            sample_contracts,
            bindings=[
                MetricSourceMapping(
                    metric_id="us.macro.gdp_nominal",
                    connector_id="worldbank.wdi",
                    dataset_id="NY.GDP.MKTP.CD",
                    profile_id="worldbank_wdi",
                    metadata={
                        "schema_description": "world development indicators nominal gdp output",
                        "docs_excerpt": "official World Bank GDP indicator documentation",
                    },
                ),
                MetricSourceMapping(
                    metric_id="us.macro.gdp_real",
                    connector_id="worldbank.wdi",
                    dataset_id="NY.GDP.MKTP.KD",
                    profile_id="worldbank_wdi",
                    metadata={
                        "schema_description": "real gdp constant price national accounts",
                    },
                ),
            ],
        )

        report = searcher.semantic_index.evaluate_benchmark(benchmark, limit=5)

        assert benchmark.benchmark_id == "fabric.semantic_discovery.core"
        assert report.benchmark_id == benchmark.benchmark_id
        assert report.benchmark_version == benchmark.benchmark_version
        assert report.total_cases >= 16
        assert report.meets_thresholds(benchmark) is True
        assert report.pass_rate >= benchmark.minimum_pass_rate
        assert report.expected_recall >= benchmark.minimum_expected_recall
        assert report.false_positive_failures <= benchmark.maximum_false_positive_failures
        assert report.category_summary["relevance"]["total"] >= 10
        assert report.category_summary["false_positive"]["passed"] == 3


# =============================================================================
# Type Mapping Tests (for Bootstrap Tool)
# =============================================================================


class TestDuckDBTypeMapping:
    """Tests for DuckDB type mapping in bootstrap tool."""

    @pytest.mark.parametrize(
        ("duckdb_type", "expected"),
        [
            ("INTEGER", "int"),
            ("BIGINT", "int"),
            ("INT8", "int"),
            ("FLOAT", "float"),
            ("DOUBLE", "float"),
            ("DECIMAL(10,2)", "float"),
            ("BOOLEAN", "boolean"),
            ("BOOL", "boolean"),
            ("VARCHAR", "string"),
            ("VARCHAR(255)", "string"),
            ("TEXT", "string"),
            ("TIMESTAMP", "datetime"),
            ("DATE", "datetime"),
            ("INTEGER[]", "array"),
            ("VARCHAR[]", "array"),
            ("JSON", "json"),
            ("STRUCT(a INT, b VARCHAR)", "json"),
            ("UNKNOWN_TYPE", "string"),
        ],
    )
    def test_type_mapping(self, duckdb_type: str, expected: str) -> None:
        """Test DuckDB type to DataType mapping."""
        import re

        duckdb_type_map = {
            "INTEGER": "int",
            "BIGINT": "int",
            "INT8": "int",
            "INT": "int",
            "FLOAT": "float",
            "DOUBLE": "float",
            "DECIMAL": "float",
            "BOOLEAN": "boolean",
            "BOOL": "boolean",
            "VARCHAR": "string",
            "TEXT": "string",
            "STRING": "string",
            "TIMESTAMP": "datetime",
            "DATE": "datetime",
            "TIME": "datetime",
            "JSON": "json",
            "STRUCT": "json",
        }

        dtype_upper = duckdb_type.upper()
        if dtype_upper.endswith("[]"):
            result = "array"
        else:
            base_type = re.split(r"[(\[]", dtype_upper)[0].strip()
            result = duckdb_type_map.get(base_type, "string")

        assert result == expected


# =============================================================================
# Integration Tests
# =============================================================================


class TestCatalogIntegration:
    """Integration tests for the full catalog workflow."""

    def test_full_workflow(self, contracts_file: Path) -> None:
        """Test the full workflow: load -> search -> bind -> validate."""
        registry = DataContractRegistry(contracts_file)

        searcher = MetricSearcher(list(registry))

        response = searcher.search("gdp")
        assert not response.needs_disambiguation

        binding = response.best_match.binding

        contract = registry.validate_binding(binding)
        assert contract.metric_id == binding.metric_id

    def test_scientist_cannot_use_arbitrary_name(self, contracts_file: Path) -> None:
        """Test that arbitrary metric names must go through search."""
        registry = DataContractRegistry(contracts_file)

        with pytest.raises(ContractNotFoundError):
            registry.get("invented.metric.name")

        searcher = MetricSearcher(list(registry))
        response = searcher.search("gdp")

        assert response.best_match is not None
