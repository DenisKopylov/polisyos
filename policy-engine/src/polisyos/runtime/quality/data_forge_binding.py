"""Runtime Data Forge snapshot/read-API binding evidence."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, Self, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core import artifacts, canon, contracts, scan_secret_and_pii
from polisyos.data_forge import read_api
from polisyos.data_forge.read_api import OfficialSnapshotAnswer
from polisyos.data_forge.read_api.surfaces import available_surfaces, surface_module
from polisyos.data_requirement import (
    CapabilityRequirementResolution,
    DataQualityMinimums,
    DataRequirementScope,
    DataRequirementSpec,
)
from polisyos.fabric.retrieval.providers import (
    RetrievalProviders,
    resolve_retrieval_providers,
)
from polisyos.ir.observation import (
    OBSERVATION_METHOD_INPUT_KIND,
    ContractCompatibilityTarget,
    ObservationMethodInputEnvelope,
)
from polisyos.pdc import ArtifactEnvelope, ArtifactRef, gy_content_hash
from polisyos.runtime.quality.adapter_contracts import (
    WORKSPACE_SOURCE_CONTRACT_FACETS,
    ConnectorAdmissionGate,
    DataRequirementAdmissionGate,
)
from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.report_registry import (
    DATA_FORGE_SNAPSHOT_BINDING_FILE,
    DATA_FORGE_SNAPSHOT_BINDING_REPORT_KEY,
)

_LEGACY_WDI_GENERIC_CONTRACT_CONTENT_HASH = (
    "sha256:1c955f0a7558b90113fff96fa7e7c03edb79b6a81306ec3d05789824f4b40216"
)

if TYPE_CHECKING:
    from polisyos.core.contracts import DataSnapshotRef
    from polisyos.data_forge.read_api.catalog import DatasetSearchResponse
    from polisyos.fabric.retrieval.custody import ResolvedFabricFetch
    from polisyos.ir.connectors import FetchResult
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobExecutionAdmission,
    )
    from polisyos.runtime.quality.substrate_registry import (
        L5CatalogAuthority,
        MeasurementRootRegistryAdmission,
        SubstrateRegistration,
        SubstrateRegistry,
    )


class _MeasurementRootEvidenceStore(artifacts.RawManifestBytesReader, Protocol):
    """CAS reads needed to revalidate a selected MeasurementRoot authority identity."""

    def get_bytes(self, artifact_id: artifacts.ArtifactID | artifacts.ArtifactRef) -> bytes:
        """Read the selected payload bytes."""
        ...

    def get_manifest(
        self, artifact_id: artifacts.ArtifactID | artifacts.ArtifactRef
    ) -> artifacts.ArtifactManifest:
        """Read the selected payload manifest."""
        ...

    def verify(
        self, artifact_id: artifacts.ArtifactID | artifacts.ArtifactRef
    ) -> artifacts.VerificationReport:
        """Verify selected payload and manifest integrity."""
        ...


def _is_artifact_store(value: object) -> TypeGuard[artifacts.ArtifactStore]:
    """Check the complete public ArtifactStore method surface structurally.

    Runtime dependency guards expose ArtifactStore methods through a proxy. Python's
    runtime Protocol check can reject that supported proxy despite its callable public
    surface, so derive the required methods from the canonical Protocol and inspect the
    value without unwrapping or trusting a backend label.
    """

    required_methods = tuple(
        name
        for name, member in vars(artifacts.ArtifactStore).items()
        if not name.startswith("_") and callable(member)
    )
    if not required_methods:
        return False
    try:
        return all(callable(getattr(value, name, None)) for name in required_methods)
    except Exception:
        return False


def _require_core_json_artifact_store(
    store: artifacts.ArtifactStore,
) -> artifacts.CoreJSONArtifactStore:
    """Require the raw-manifest capability before reading semantic Core JSON."""
    from polisyos.core.artifacts import matches_artifact_store_protocol

    if not matches_artifact_store_protocol(store, artifacts.CoreJSONArtifactStore):
        raise CanonicalProfileRefusalError("canon_profile_raw_manifest_unavailable")
    return store


DATA_FORGE_SNAPSHOT_BINDING_SCHEMA_VERSION = "policyos.runtime.data_forge_snapshot_binding.v1"
DATA_FORGE_SNAPSHOT_BINDING_GATE = "data_forge_snapshot_binding_valid"
DATA_FORGE_SNAPSHOT_BINDING_LAYER = "data_forge_snapshot_binding"
DATA_FORGE_SNAPSHOT_BINDING_PHASE = "data_forge_snapshot_binding"
DEFAULT_DATA_FORGE_SNAPSHOT_TTL_SECONDS = 60 * 60 * 24 * 90
WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION = "policyos.policy_design_case.layer3_gy_loop.v1"
FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION = "policyos.gy.fabric_measurement_root.v2"
WORKSPACE_RECORDED_PANEL_SCHEMA_VERSION = "policyos.gy.phase2.recorded_panel_measurement_root.v3"
RECORDED_PANEL_BINDING_SCHEMA_VERSION = "policyos.gy.phase2.recorded_panel_method_binding.v2"
_RECORDED_PANEL_TARGET = {
    "contract_id": "foundry.causal.panel_observational_data.v1",
    "contract_fqn": "polisyos.foundry.methods.catalog.causal.protocols.PanelObservationalData",
}
REQUIRED_DATA_FORGE_SNAPSHOT_ROLES = ("legal", "catalog", "academic", "domain")
DATA_FORGE_SNAPSHOT_ROLE_SURFACES = {
    "legal": "legal",
    "catalog": "catalog",
    "academic": "academic",
    "domain": "ukraine",
}
_PASS_STATUSES = {"pass", "passed", "ok", "success"}
_LOCAL_PATH_PREFIXES = ("/", "./", "../", "~", "file://")
_BROAD_REQUIREMENT_KINDS = {
    "broad_bundle",
    "broad_context",
    "broad_dataset_label",
    "context_inventory",
    "dataset_bundle",
    "generic_dataset",
}
_TIME_ROLES = {
    "detection_time",
    "freshness_time",
    "ingestion_time",
    "observation_time",
    "publication_time",
    "release_time",
    "replay_time",
    "snapshot_time",
    "transaction_time",
    "valid_time",
}
_RECORDED_WORLD_BANK_MEASUREMENT_ROWS: dict[str, tuple[dict[str, Any], ...]] = {
    "FX.OWN.TOTL.ZS": (
        {
            "row_id": "worldbank-findex-ukr-fx-own-totl-zs-2024",
            "evidence_kind": "measurement",
            "indicator_id": "FX.OWN.TOTL.ZS",
            "indicator_name": (
                "Account ownership at a financial institution or with a mobile-money-service "
                "provider (% of population ages 15+)"
            ),
            "country_code": "UA",
            "country_iso3": "UKR",
            "country_name": "Ukraine",
            "year": 2024,
            "value": 87.581225854266,
            "unit": "percent_of_population_ages_15_plus",
            "source_ref": (
                "https://api.worldbank.org/v2/country/UKR/indicator/FX.OWN.TOTL.ZS?format=json"
            ),
            "source_observed_at": "2026-06-16T00:00:00Z",
            "cassette_ref": "recorded-worldbank-api:UKR:FX.OWN.TOTL.ZS:2024",
        },
        {
            "row_id": "worldbank-findex-ukr-fx-own-totl-zs-2021",
            "evidence_kind": "measurement",
            "indicator_id": "FX.OWN.TOTL.ZS",
            "indicator_name": (
                "Account ownership at a financial institution or with a mobile-money-service "
                "provider (% of population ages 15+)"
            ),
            "country_code": "UA",
            "country_iso3": "UKR",
            "country_name": "Ukraine",
            "year": 2021,
            "value": 83.5648133398349,
            "unit": "percent_of_population_ages_15_plus",
            "source_ref": (
                "https://api.worldbank.org/v2/country/UKR/indicator/FX.OWN.TOTL.ZS?format=json"
            ),
            "source_observed_at": "2026-06-16T00:00:00Z",
            "cassette_ref": "recorded-worldbank-api:UKR:FX.OWN.TOTL.ZS:2021",
        },
        {
            "row_id": "worldbank-findex-ukr-fx-own-totl-zs-2017",
            "evidence_kind": "measurement",
            "indicator_id": "FX.OWN.TOTL.ZS",
            "indicator_name": (
                "Account ownership at a financial institution or with a mobile-money-service "
                "provider (% of population ages 15+)"
            ),
            "country_code": "UA",
            "country_iso3": "UKR",
            "country_name": "Ukraine",
            "year": 2017,
            "value": 62.9023288438411,
            "unit": "percent_of_population_ages_15_plus",
            "source_ref": (
                "https://api.worldbank.org/v2/country/UKR/indicator/FX.OWN.TOTL.ZS?format=json"
            ),
            "source_observed_at": "2026-06-16T00:00:00Z",
            "cassette_ref": "recorded-worldbank-api:UKR:FX.OWN.TOTL.ZS:2017",
        },
    ),
}


class _CatalogRecordProtocol(Protocol):
    id: str
    source: str
    execution_tier: str
    connector_type: str
    search_mode: Literal["text", "vector"] | None
    vector_refusal_code: str | None

    def model_dump(self, *, mode: str) -> dict[str, object]:
        """Return a JSON payload for the catalog record."""

        ...


class CatalogGraphProtocol(Protocol):
    """Minimal DatasetCatalogGraph surface consumed by the workspace measurement producer."""

    def search_datasets(
        self,
        query: str,
        *,
        top_k: int,
        explain: bool,
    ) -> list[_CatalogRecordProtocol]:
        """Return ranked dataset matches for a construct/scope query."""

        ...

    def search_datasets_with_status(
        self,
        query: str,
        *,
        top_k: int,
        explain: bool,
    ) -> DatasetSearchResponse:
        """Return query rows and their retrieval status atomically."""

        ...

    def get_distributions(self, dataset_id: str) -> list[object]:
        """Return distribution metadata for one dataset id."""

        ...

    def resolve_fetch_target(self, dataset_id: str) -> object | None:
        """Return the fetch target for one dataset id, if available."""

        ...


def _search_catalog_with_status(
    catalog_graph: CatalogGraphProtocol,
    query: str,
    *,
    top_k: int,
    explain: bool,
) -> DatasetSearchResponse:
    """Read one catalog query and keep its mode/refusal attached to its rows."""
    from polisyos.data_forge.read_api.catalog import DatasetSearchResponse

    status_search = getattr(catalog_graph, "search_datasets_with_status", None)
    if callable(status_search):
        response = status_search(query, top_k=top_k, explain=explain)
        if isinstance(response, DatasetSearchResponse):
            return response
        payload = (
            response.model_dump(mode="python")
            if callable(getattr(response, "model_dump", None))
            else response
        )
        try:
            return DatasetSearchResponse.model_validate(payload)
        except TypeError, ValueError:
            return DatasetSearchResponse(limitation_code="query_status_unavailable")

    rows = catalog_graph.search_datasets(query, top_k=top_k, explain=explain)
    return DatasetSearchResponse.from_result_rows(rows)


class _SourceRequirementScopeProtocol(Protocol):
    fixture_id: str
    construct_scope_query: str
    jurisdiction: str
    population: str
    time_horizon: str


class _WorkspaceFixtureManifestProtocol(_SourceRequirementScopeProtocol, Protocol):
    expected_catalog_binding_refs: list[str]
    expected_connector_profile: str
    expected_producer_root_kind: str


class MeasurementRootBindingError(RuntimeError):
    """Raised when a workspace measurement-root catalog binding cannot be produced."""


class FabricMeasurementRootBindingError(MeasurementRootBindingError, ValueError):
    """A current Fabric root refusal consumable by N9's typed failure boundary."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class RecordedPanelSource(BaseModel):
    """Paths to the recorded calibration owner's source and custody manifest."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    parquet_path: Path
    manifest_path: Path


class RecordedPanelRecipe(BaseModel):
    """Data-only row selection with an explicitly assumed treatment assignment."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    entity_ids: tuple[str, ...] = ("42032422", "41865032", "41433726")
    period_start: date = date(2018, 5, 1)
    period_end: date = date(2019, 2, 1)
    period_count: int = Field(default=10, ge=2)
    family: str = "budget_flows"
    metric_id: str = "amount"
    treatment: tuple[Literal[0, 1], ...] = (1, 0, 0)
    time_treatment: int = Field(default=5, ge=0)
    aggregation: Literal["exact_binary64_sum_observed_value_by_entity_and_period_round_6"] = (
        "exact_binary64_sum_observed_value_by_entity_and_period_round_6"
    )

    @model_validator(mode="after")
    def validate_panel(self) -> Self:
        """Require a nonempty, unique panel and a matching assignment shape."""
        if len(self.entity_ids) < 2 or len(set(self.entity_ids)) != len(self.entity_ids):
            raise ValueError("recorded panel requires distinct entities")
        if any(not value.strip() for value in (*self.entity_ids, self.family, self.metric_id)):
            raise ValueError("recorded panel selectors must not be empty")
        if len(self.treatment) != len(self.entity_ids) or self.time_treatment >= self.period_count:
            raise ValueError("recorded panel assignment shape mismatch")
        if self.period_start > self.period_end:
            raise ValueError("recorded panel period order mismatch")
        return self


class RecordedPanelBindingReceipt(BaseModel):
    """Recomputable custody of measured values, without causal identification."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["policyos.gy.phase2.recorded_panel_method_binding.v2"] = (
        RECORDED_PANEL_BINDING_SCHEMA_VERSION
    )
    source: RecordedPanelSource
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_size_bytes: int = Field(gt=0)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    recipe: RecordedPanelRecipe
    selected_rows_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    selected_row_count: int = Field(gt=0)
    method_fqn: str
    method_signature_digest: str
    contract_target: dict[str, str]
    observational_data_ref: artifacts.ArtifactRef
    measured_fields: tuple[Literal["outcome"], Literal["unit_ids"], Literal["time_index"]] = (
        "outcome",
        "unit_ids",
        "time_index",
    )
    assumed_fields: tuple[Literal["treatment"], Literal["time_treatment"]] = (
        "treatment",
        "time_treatment",
    )
    decision_grade: Literal["descriptive_only"] = "descriptive_only"
    causal_identification_established: Literal[False] = False
    predicate_provenance: Literal["recomputed"] = "recomputed"


class RecordedPanelMethodInput(BaseModel):
    """Validated method payload and the CAS receipt the consumer must recheck."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    contract_target: dict[str, str]
    contract_payload: dict[str, Any]
    observational_data_ref: artifacts.ArtifactRef
    binding_receipt_ref: artifacts.ArtifactRef
    receipt: RecordedPanelBindingReceipt


class FabricMeasurementRootPayload(BaseModel):
    """Bind returned observations to a replayed Fabric and catalog custody chain.

    This root establishes custody of the returned records, not independent
    external source truth, effect accuracy, or publication authority.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.gy.fabric_measurement_root.v2"] = (
        FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION
    )
    design_problem: DesignProblem
    source_requirement: DataRequirementSpec
    fetch_receipt_ref: artifacts.ArtifactRef
    payload_ref: artifacts.ArtifactRef
    catalog_binding_ref: artifacts.ArtifactRef
    source_agreement_checked_at: datetime
    connector_contract_id: str = Field(min_length=1)
    connector_contract_version: str = Field(min_length=1)
    connector_contract_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    producer_root_kind: Literal["measurement"] = "measurement"
    observed_row_count: int = Field(gt=0)
    verification_basis: Literal["recomputed_from_current_registered_source"] = (
        "recomputed_from_current_registered_source"
    )
    authority_scope: Literal["returned_observations_custody_only"] = (
        "returned_observations_custody_only"
    )
    limitation: Literal["retrieval_custody_does_not_establish_source_truth"] = (
        "retrieval_custody_does_not_establish_source_truth"
    )

    @model_validator(mode="after")
    def validate_verification_time(self) -> Self:
        """Keep current-source verification time distinct from historic fetch time."""
        if (
            self.source_agreement_checked_at.tzinfo is None
            or self.source_agreement_checked_at.utcoffset() != timedelta(0)
        ):
            raise ValueError("measurement_root_verification_time_requires_utc")
        return self


@dataclass(frozen=True, slots=True)
class MeasurementRootExecutionBinding:
    """Carry one exact immutable control-job admission into measurement custody."""

    admission: ControlJobExecutionAdmission
    status: Literal["established", "not_established"]
    limitation_code: str | None = None
    selected_data_snapshot_ref: DataSnapshotRef | None = None

    @property
    def authority_eligible(self) -> bool:
        """Return whether the admitted job and scope bind all emitted identities."""
        return self.status == "established" and self.limitation_code is None


def bind_measurement_root_execution_scope(
    *,
    admission: object,
    job: object,
    execution_scope: object,
    selected_data_snapshot_ref: object | None = None,
) -> MeasurementRootExecutionBinding:
    """Bind the exact store-read admission; never infer scope from caller data or artifacts."""
    from polisyos.core.contracts import DataSnapshotRef
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobExecutionAdmission,
        ControlJobExecutionScope,
        ControlJobRecord,
    )

    if selected_data_snapshot_ref is not None and (
        type(selected_data_snapshot_ref) is not DataSnapshotRef
        or selected_data_snapshot_ref.kind != "fabric.data_snapshot"
        or selected_data_snapshot_ref.media_type != "application/json"
        or selected_data_snapshot_ref.manifest_profile_sha256 is None
    ):
        raise FabricMeasurementRootBindingError("measurement_root_selected_snapshot_ref_invalid")

    if (
        type(admission) is not ControlJobExecutionAdmission
        or type(job) is not ControlJobRecord
        or type(execution_scope) is not ControlJobExecutionScope
    ):
        raise FabricMeasurementRootBindingError("measurement_root_execution_admission_invalid")
    if (
        admission.job is not job
        or admission.scope is not execution_scope
        or admission.attempt != job.attempt
        or admission.job.attempt != admission.attempt
    ):
        raise FabricMeasurementRootBindingError("measurement_root_execution_admission_mismatch")
    if execution_scope.status not in {"established", "not_established"}:
        raise FabricMeasurementRootBindingError("measurement_root_execution_scope_invalid")
    if execution_scope.status == "not_established":
        limitation = "control_job_execution_scope_not_established"
    elif (
        not isinstance(execution_scope.tenant_id, str)
        or not execution_scope.tenant_id.strip()
        or not isinstance(execution_scope.cell_id, str)
        or not execution_scope.cell_id.strip()
        or not isinstance(execution_scope.actor_subject, str)
        or not execution_scope.actor_subject.strip()
        or execution_scope.actor_authenticated is not True
        or not isinstance(execution_scope.actor_roles, tuple)
        or any(
            not isinstance(role, str) or not role.strip() for role in execution_scope.actor_roles
        )
        or tuple(sorted(set(execution_scope.actor_roles))) != execution_scope.actor_roles
        or not isinstance(job.job_id, str)
        or not job.job_id.strip()
        or not isinstance(job.run_id, str)
        or not job.run_id.strip()
        or not isinstance(job.effective_execution_profile, str)
        or not job.effective_execution_profile.strip()
        or (
            job.requested_execution_profile is not None
            and (
                not isinstance(job.requested_execution_profile, str)
                or not job.requested_execution_profile.strip()
            )
        )
    ):
        limitation = "control_job_measurement_binding_incomplete"
    else:
        limitation = None
    return MeasurementRootExecutionBinding(
        admission=admission,
        status=execution_scope.status,
        limitation_code=limitation,
        selected_data_snapshot_ref=selected_data_snapshot_ref,
    )


def _require_measurement_root_execution_binding(
    binding: MeasurementRootExecutionBinding | None,
) -> MeasurementRootExecutionBinding:
    """Reconcile the binding's status from its exact captured admission."""
    from polisyos.core.contracts import DataSnapshotRef

    if type(binding) is not MeasurementRootExecutionBinding:
        raise FabricMeasurementRootBindingError("measurement_root_execution_scope_not_established")
    if binding.selected_data_snapshot_ref is not None and (
        type(binding.selected_data_snapshot_ref) is not DataSnapshotRef
        or binding.selected_data_snapshot_ref.kind != "fabric.data_snapshot"
        or binding.selected_data_snapshot_ref.media_type != "application/json"
        or binding.selected_data_snapshot_ref.manifest_profile_sha256 is None
    ):
        raise FabricMeasurementRootBindingError("measurement_root_selected_snapshot_ref_invalid")
    try:
        admission = binding.admission
        derived = bind_measurement_root_execution_scope(
            admission=admission,
            job=admission.job,
            execution_scope=admission.scope,
        )
    except FabricMeasurementRootBindingError:
        raise
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        raise FabricMeasurementRootBindingError(
            "measurement_root_execution_scope_not_established"
        ) from exc
    if (
        not derived.authority_eligible
        or binding.status != derived.status
        or binding.limitation_code != derived.limitation_code
    ):
        raise FabricMeasurementRootBindingError("measurement_root_execution_scope_not_established")
    return binding


def _measurement_root_scope_obligation(
    binding: MeasurementRootExecutionBinding | None,
) -> list[str]:
    if type(binding) is MeasurementRootExecutionBinding and binding.authority_eligible:
        return []
    code = binding.limitation_code if type(binding) is MeasurementRootExecutionBinding else None
    return [code or "control_job_execution_scope_not_established"]


def resolve_measurement_root_selected_profile(
    *,
    store: artifacts.ArtifactStore,
    payload_ref: str,
    payload_schema_ref: str,
    manifest_profile_sha256: str,
    envelope_content_hash: str,
    expected_run_id: str | None,
    expected_job_id: str | None,
) -> tuple[artifacts.ArtifactManifest, Mapping[str, Any]]:
    """Reconcile one selected output profile against the actual producer write.

    The immutable Core manifest is the durable witness. Candidate writes are
    recomputed from the source-owned write options; scoped writes reuse the
    existing CAS authority-envelope and diagnostic-event verifier.
    """
    from polisyos.core.artifacts import (
        artifact_manifest_profile_sha256,
        expected_artifact_manifest_for_write,
        read_core_json_artifact,
        read_core_manifest_profile,
    )
    from polisyos.pdc import gy_content_hash

    try:
        artifact_id = artifacts.ArtifactID(payload_ref)
        if payload_schema_ref == WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION:
            expected_schema = artifacts.SchemaInfo(
                name=WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION,
                version="v1",
            )
        elif payload_schema_ref == FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION:
            expected_schema = artifacts.SchemaInfo(
                name=FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION,
                version="v2",
            )
        else:
            raise ValueError("measurement_root_selected_profile_schema_mismatch")
        selected_ref = artifacts.ArtifactRef(
            artifact_id=artifact_id,
            kind="policyos.gy.measurement_root_payload",
            media_type="application/json",
            manifest_profile_sha256=manifest_profile_sha256,
        )
        manifest = contracts.epoch._preflight_core_manifest_profile(
            store=store,
            selector=selected_ref,
            expected_kind="policyos.gy.measurement_root_payload",
            expected_media_type="application/json",
            expected_schema=expected_schema,
            expected_canon=artifacts.CanonInfo.from_spec(canon.CanonSpec(forbid_floats=False)),
            require_selected_profile=True,
            expected_inputs=contracts.epoch._PayloadDerivedManifestInputClosure(
                "measurement-root payload", "ordered"
            ),
        )
        raw = store.get_bytes(selected_ref)
        if not store.verify(selected_ref).ok:
            raise ValueError("measurement_root_selected_profile_integrity_failed")
        payload_read = read_core_json_artifact(
            store,
            selected_ref,
            raw_payload_bytes=raw,
            manifest_profile_sha256=manifest_profile_sha256,
        )
        payload = payload_read.value
        if not isinstance(payload, Mapping):
            raise ValueError("measurement_root_selected_payload_not_object")

        if payload_schema_ref == WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION:
            if manifest.authority is None:
                options = _measurement_root_put_options(fabric_fetch_ref=None)
                expected_manifest = expected_artifact_manifest_for_write(
                    artifact_id=artifact_id,
                    data=raw,
                    opts=options,
                    created_at=manifest.created_at,
                )
                expected_profile = artifact_manifest_profile_sha256(expected_manifest)
                if expected_profile != manifest_profile_sha256:
                    raise ValueError("measurement_root_selected_profile_producer_contract_mismatch")
            else:
                options = _measurement_root_put_options(fabric_fetch_ref=None)
                _verify_scoped_measurement_root_profile(
                    store=store,
                    selected_ref=selected_ref,
                    manifest=manifest,
                    options=options,
                    expected_run_id=expected_run_id,
                    expected_job_id=expected_job_id,
                )
        elif payload_schema_ref == FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION:
            fabric_payload = FabricMeasurementRootPayload.model_validate(payload)
            options = _measurement_root_put_options(
                fabric_fetch_ref=fabric_payload.fetch_receipt_ref
            )
            if manifest.authority is None:
                raise ValueError("measurement_root_fabric_authority_profile_missing")
            _verify_scoped_measurement_root_profile(
                store=store,
                selected_ref=selected_ref,
                manifest=manifest,
                options=options,
                expected_run_id=expected_run_id,
                expected_job_id=expected_job_id,
            )
        else:
            raise ValueError("measurement_root_selected_profile_schema_mismatch")

        final_manifest, _final_declaration = read_core_manifest_profile(
            store, selected_ref, manifest_profile_sha256=manifest_profile_sha256
        )
        final_raw = store.get_bytes(selected_ref)
        if (
            final_manifest != manifest
            or final_raw != raw
            or hashlib.sha256(raw).hexdigest() != artifact_id.hex
            or not store.verify(selected_ref).ok
            or gy_content_hash(payload) != envelope_content_hash
        ):
            raise MeasurementRootBindingError(
                "measurement_root_selected_profile_changed_after_read"
            )
        return manifest, payload
    except MeasurementRootBindingError:
        raise
    except (AttributeError, OSError, TypeError, ValueError, RuntimeError) as exc:
        raise MeasurementRootBindingError(
            "measurement_root_selected_profile_producer_contract_mismatch"
        ) from exc


def _verify_scoped_measurement_root_profile(
    *,
    store: artifacts.ArtifactStore,
    selected_ref: artifacts.ArtifactRef,
    manifest: artifacts.ArtifactManifest,
    options: artifacts.PutOptions,
    expected_run_id: str | None,
    expected_job_id: str | None,
) -> None:
    """Reuse the existing authority writer verifier for scoped CAS views."""
    from polisyos.core.artifacts import read_core_json_artifact
    from polisyos.core.canon import CanonSpec
    from polisyos.runtime.http.services.control.artifacts import (
        _identity_context_from_fields,
        verify_runtime_authority_artifact_identity,
    )
    from polisyos.runtime.quality.authority import EvidenceAuthorityEnvelope
    from polisyos.runtime.quality.diagnostic_events import DiagnosticEvent

    authority = manifest.authority
    if authority is None or expected_run_id is None or expected_job_id is None:
        raise ValueError("measurement_root_authority_subject_not_established")
    producer = manifest.producer
    authority_ref = artifacts.resolve_authority_envelope_ref(store, authority)
    authority_payload = read_core_json_artifact(store, authority_ref).value
    envelope = EvidenceAuthorityEnvelope.model_validate(authority_payload)
    event_ref = artifacts.ArtifactRef(
        artifact_id=artifacts.ArtifactID(authority.diagnostic_event_ref),
        kind="runtime_quality.diagnostic_event",
        media_type="application/json",
        manifest_profile_sha256=authority.diagnostic_event_manifest_profile_sha256,
    )
    event = DiagnosticEvent.model_validate(read_core_json_artifact(store, event_ref).value)
    if (
        envelope.run_id != expected_run_id
        or envelope.job_id != expected_job_id
        or envelope.artifact_ref != str(selected_ref.artifact_id)
        or envelope.cas_ref != str(selected_ref.artifact_id)
        or envelope.payload_sha256 != selected_ref.artifact_id.hex
        or envelope.producer_component != (producer.component if producer is not None else None)
        or envelope.producer_version != (producer.version if producer is not None else None)
        or event.run_id != expected_run_id
        or event.job_id != expected_job_id
        or event.payload_ref != str(selected_ref.artifact_id)
        or event.artifact_refs != (str(selected_ref.artifact_id),)
    ):
        raise ValueError("measurement_root_authority_subject_or_profile_mismatch")
    values = envelope.model_dump(mode="python")
    values.update(
        {
            "event_id": event.event_id,
            "event_source": event.event_source,
            "event_type": event.event_type,
            "event_subject": event.event_subject,
            "state_before": event.state_before,
            "state_after": event.state_after,
        }
    )
    expected_context = _identity_context_from_fields(
        options, values, CanonSpec(forbid_floats=False)
    )
    verified = verify_runtime_authority_artifact_identity(
        store,
        artifact_id=selected_ref,
        opts=options,
        expected_context=expected_context,
    )
    if verified.cas_ref.manifest_profile_sha256 != selected_ref.manifest_profile_sha256:
        raise ValueError("measurement_root_authority_selected_profile_drift")


def _measurement_root_put_options(
    *, fabric_fetch_ref: artifacts.ArtifactRef | None
) -> artifacts.PutOptions:
    if fabric_fetch_ref is not None and fabric_fetch_ref.manifest_profile_sha256 is None:
        raise FabricMeasurementRootBindingError("measurement_root_selected_profile_missing")
    schema_name = (
        FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION
        if fabric_fetch_ref is not None
        else WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION
    )
    schema_epoch = "v2" if fabric_fetch_ref is not None else "v1"
    inputs = (
        [artifacts.input_ref_from_artifact_ref(fabric_fetch_ref, role="fabric_fetch")]
        if fabric_fetch_ref is not None
        else []
    )
    return artifacts.PutOptions(
        kind="policyos.gy.measurement_root_payload",
        media_type="application/json",
        schema=artifacts.SchemaInfo(name=schema_name, version=schema_epoch),
        producer=artifacts.ProducerInfo(
            component="polisyos.runtime.quality.data_forge_binding.MeasurementRootProducer",
            version="2.0.0" if fabric_fetch_ref is not None else "1.0.0",
        ),
        inputs=inputs,
        canon=artifacts.CanonInfo.from_spec(canon.CanonSpec(forbid_floats=False)),
    )


@dataclass(frozen=True, slots=True)
class MeasurementRootProfileWitness:
    """Freeze one exact Core profile selected by an actual producer invocation."""

    envelope_artifact_id: str
    envelope_artifact_type: str
    envelope_content_hash: str
    payload_artifact_id: str
    payload_kind: str
    payload_media_type: str
    payload_manifest_profile_sha256: str
    payload_schema_ref: str
    producer_component: str
    producer_version: str
    run_id: str | None
    job_id: str | None


class MeasurementRootProducer:
    """Produce CAS-backed BaseDataset artifacts from DatasetCatalogGraph bindings."""

    def __init__(
        self,
        *,
        artifact_store: artifacts.ArtifactStore | None = None,
        execution_scope_binding: MeasurementRootExecutionBinding | None = None,
    ) -> None:
        if artifact_store is not None and not _is_artifact_store(artifact_store):
            raise TypeError("measurement_root_artifact_store_invalid")
        if (
            execution_scope_binding is not None
            and type(execution_scope_binding) is not MeasurementRootExecutionBinding
        ):
            raise TypeError("measurement_root_execution_binding_invalid")
        self._artifact_store = artifact_store
        self._execution_scope_binding = execution_scope_binding
        self._selected_profile_witness: MeasurementRootProfileWitness | None = None

    @property
    def selected_profile_witness(self) -> MeasurementRootProfileWitness | None:
        """Return the immutable profile captured by the latest producer invocation."""
        return self._selected_profile_witness

    def produce_from_catalog(
        self,
        manifest: _WorkspaceFixtureManifestProtocol,
        catalog_graph: CatalogGraphProtocol,
    ) -> ArtifactEnvelope:
        """Resolve a pinned construct through DatasetCatalogGraph and persist its root."""
        envelope, witness = self._produce_from_catalog_with_profile_witness(
            manifest=manifest,
            catalog_graph=catalog_graph,
        )
        self._selected_profile_witness = witness
        return envelope

    def _produce_from_catalog_with_profile_witness(
        self,
        *,
        manifest: _WorkspaceFixtureManifestProtocol,
        catalog_graph: CatalogGraphProtocol,
    ) -> tuple[ArtifactEnvelope, MeasurementRootProfileWitness]:
        """Return the envelope and immutable selector captured from its CAS write."""

        self._selected_profile_witness = None
        if self._artifact_store is None:
            raise MeasurementRootBindingError("measurement_root_store_not_established")
        binding = self._execution_scope_binding
        search_response = _search_catalog_with_status(
            catalog_graph,
            manifest.construct_scope_query,
            top_k=20,
            explain=True,
        )
        hits = search_response.results
        expected_refs = set(manifest.expected_catalog_binding_refs)
        expected_hits = [hit for hit in hits if hit.id in expected_refs]
        selected = next(
            (
                hit
                for hit in expected_hits
                if measurement_rows_for_catalog_payload(hit.model_dump(mode="json"))
            ),
            None,
        )
        if selected is None:
            selected = next(iter(expected_hits), None)
        if selected is None:
            selected = next(
                (
                    hit
                    for hit in hits
                    if hit.source == manifest.expected_connector_profile
                    and hit.execution_tier == "transport_ready"
                ),
                None,
            )
        if selected is None:
            query_status_code = (
                search_response.vector_refusal_code or search_response.limitation_code
            )
            query_status = f"; search_mode={search_response.search_mode or 'unavailable'}"
            if query_status_code:
                query_status += f"; query_status_code={query_status_code}"
            raise MeasurementRootBindingError(
                f"catalog binding not found for fixture {manifest.fixture_id}{query_status}"
            )
        distributions = [
            distribution.model_dump(mode="json")
            for distribution in catalog_graph.get_distributions(selected.id)
        ]
        connector_type = selected.connector_type or (
            str(distributions[0].get("connector_type")) if distributions else ""
        )
        connector_gate = ConnectorAdmissionGate().evaluate(connector_type)
        if connector_gate.status != "applicable":
            raise MeasurementRootBindingError(
                f"connector admission failed for {connector_type}: {connector_gate.status}"
            )
        (
            data_requirement_spec,
            source_contract_requirement,
        ) = source_requirement_for_catalog_binding(
            manifest=manifest,
            selected=selected,
            distributions=distributions,
            connector_type=connector_type,
        )
        source_contract_gate = DataRequirementAdmissionGate().evaluate(data_requirement_spec)
        if source_contract_gate.status != "applicable":
            raise MeasurementRootBindingError(
                "source-contract admission failed before measurement-root fetch"
            )
        selected_payload = canonical_catalog_result_for_workspace_loop(
            selected.model_dump(mode="json")
        )
        measurement_rows = measurement_rows_for_catalog_payload(selected_payload)
        if manifest.expected_producer_root_kind == "measurement" and not measurement_rows:
            raise MeasurementRootBindingError(
                "measurement-root admission failed: no recorded source measurement rows"
            )
        payload = {
            "fixture_id": manifest.fixture_id,
            "catalog_binding_refs": [selected.id],
            "catalog_result": selected_payload,
            "catalog_search_status": {
                "query": manifest.construct_scope_query,
                **search_response.model_dump(
                    mode="json",
                    exclude={"results"},
                    exclude_none=True,
                ),
            },
            "connector_profile": manifest.expected_connector_profile,
            "producer_root_kind": manifest.expected_producer_root_kind,
            "measurement_rows": measurement_rows,
            "distributions": distributions,
            "fetch_target": _model_dump_or_none(catalog_graph.resolve_fetch_target(selected.id)),
            "applicability_result": connector_gate.model_dump(mode="json"),
            "source_contract_admission": source_contract_gate.model_dump(mode="json"),
            "data_requirement_spec": data_requirement_spec.model_dump(mode="json"),
            "source_contract_requirement": source_contract_requirement,
        }
        selected_payload_ref = self._persist_payload(payload, execution_scope_binding=binding)
        if selected_payload_ref.manifest_profile_sha256 is None:
            raise ValueError("measurement_root_selected_profile_missing")
        payload_ref = str(selected_payload_ref.artifact_id)
        payload_manifest_profile_sha256 = selected_payload_ref.manifest_profile_sha256
        artifact_slug = _gy_slug(manifest.fixture_id)
        producer_root = ArtifactRef.from_payload(
            artifact_id=f"measurement-root-{artifact_slug}",
            artifact_type="MeasurementRoot",
            payload={
                "dataset_id": selected.id,
                "connector_type": connector_type,
                "producer_root_kind": manifest.expected_producer_root_kind,
                "measurement_row_count": len(measurement_rows),
                "measurement_row_refs": [row["row_id"] for row in measurement_rows],
            },
            schema_ref=WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION,
            uri=f"gy://slice0/{manifest.fixture_id}/measurement-root",
            version="v1",
        )
        ref = ArtifactRef.from_payload(
            artifact_id=f"base-{artifact_slug}",
            artifact_type="BaseDataset",
            payload=payload,
            schema_ref=WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION,
            uri=f"gy://slice0/{manifest.fixture_id}/base-dataset",
            version="v1",
        )
        envelope = ArtifactEnvelope(
            ref=ref,
            payload_ref=payload_ref,
            payload_manifest_profile_sha256=payload_manifest_profile_sha256,
            payload_schema_ref=WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION,
            lifecycle_state="shadow",
            created_by={
                "kind": "producer",
                "component": "polisyos.runtime.quality.data_forge_binding.MeasurementRootProducer",
            },
            producer_operation={
                "invocation_id": "invoke-bind",
                "operation_id": "slice0.bind.catalog",
                "operation_version": "v1",
            },
            input_artifacts=[],
            producer_roots=[producer_root],
            obligations=_measurement_root_scope_obligation(binding),
            verification={"latest_applicability_result": source_contract_gate.result_id},
        )
        options = _measurement_root_put_options(fabric_fetch_ref=None)
        admission = binding.admission if type(binding) is MeasurementRootExecutionBinding else None
        selected_witness = MeasurementRootProfileWitness(
            envelope_artifact_id=envelope.ref.artifact_id,
            envelope_artifact_type=envelope.ref.artifact_type,
            envelope_content_hash=envelope.ref.content_hash,
            payload_artifact_id=payload_ref,
            payload_kind=options.kind,
            payload_media_type=options.media_type,
            payload_manifest_profile_sha256=payload_manifest_profile_sha256,
            payload_schema_ref=WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION,
            producer_component=options.producer.component,
            producer_version=options.producer.version,
            run_id=admission.job.run_id if admission is not None else None,
            job_id=admission.job.job_id if admission is not None else None,
        )
        return envelope, selected_witness

    def produce_from_fabric_fetch(
        self,
        *,
        fetch_receipt_ref: artifacts.ArtifactRef,
        catalog: read_api.catalog.DatasetCatalogGraph,
        providers: RetrievalProviders | None = None,
        design_problem: DesignProblem | None = None,
        source_requirement: DataRequirementSpec | None = None,
    ) -> ArtifactEnvelope:
        """Replay a real full fetch before emitting its measurement-root envelope."""

        if self._artifact_store is None:
            raise FabricMeasurementRootBindingError("measurement_root_store_not_established")
        execution_scope_binding = _require_measurement_root_execution_binding(
            self._execution_scope_binding
        )
        if not isinstance(design_problem, DesignProblem) or not isinstance(
            source_requirement, DataRequirementSpec
        ):
            raise FabricMeasurementRootBindingError("measurement_root_source_requirement_missing")
        problem = DesignProblem.model_validate(design_problem.model_dump(mode="python"))
        requirement = DataRequirementSpec.model_validate(
            source_requirement.model_dump(mode="python")
        )
        from polisyos.fabric.retrieval.custody import resolve_persisted_fetch

        active_providers = providers or resolve_retrieval_providers()
        resolved = resolve_persisted_fetch(
            store=self._artifact_store,
            fetch_receipt_ref=fetch_receipt_ref,
            catalog=catalog,
            providers=active_providers,
        )
        self._selected_profile_witness = None
        payload = _fabric_measurement_payload(
            resolved,
            catalog=catalog,
            design_problem=problem,
            source_requirement=requirement,
            providers=active_providers,
            allow_historical_wdi=(resolved.used_plan.connector_id == "worldbank.wdi"),
        )
        selected_payload_ref = self._persist_payload(
            payload.model_dump(mode="json"),
            fabric_fetch_ref=resolved.fetch_receipt_ref,
            source_checked_at=resolved.checked_at,
            execution_scope_binding=execution_scope_binding,
        )
        envelope = _fabric_measurement_envelope(
            payload,
            str(selected_payload_ref.artifact_id),
            payload_manifest_profile_sha256=selected_payload_ref.manifest_profile_sha256,
            execution_scope_binding=execution_scope_binding,
        )
        options = _measurement_root_put_options(fabric_fetch_ref=resolved.fetch_receipt_ref)
        self._selected_profile_witness = MeasurementRootProfileWitness(
            envelope_artifact_id=envelope.ref.artifact_id,
            envelope_artifact_type=envelope.ref.artifact_type,
            envelope_content_hash=envelope.ref.content_hash,
            payload_artifact_id=str(selected_payload_ref.artifact_id),
            payload_kind=options.kind,
            payload_media_type=options.media_type,
            payload_manifest_profile_sha256=(selected_payload_ref.manifest_profile_sha256 or ""),
            payload_schema_ref=FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION,
            producer_component=options.producer.component,
            producer_version=options.producer.version or "",
            run_id=execution_scope_binding.admission.job.run_id,
            job_id=execution_scope_binding.admission.job.job_id,
        )
        return envelope

    def _persist_payload(
        self,
        payload: dict[str, Any],
        *,
        fabric_fetch_ref: artifacts.ArtifactRef | None = None,
        source_checked_at: datetime | None = None,
        execution_scope_binding: MeasurementRootExecutionBinding | None = None,
    ) -> artifacts.ArtifactRef:
        if self._artifact_store is None:
            raise MeasurementRootBindingError("measurement_root_store_not_established")
        scan = scan_secret_and_pii(
            payload,
            scope="DAG bundles",
            artifact_ref_or_route="gy-measurement-root://payload",
            redact=False,
            block_on_findings=True,
        )
        if scan.has_findings:
            raise MeasurementRootBindingError(
                "Measurement-root payload blocked by secret/PII scan: "
                + ",".join(scan.finding_kinds)
            )
        if (
            type(execution_scope_binding) is not MeasurementRootExecutionBinding
            or not execution_scope_binding.authority_eligible
        ):
            from polisyos.core.security import clear_tenant_context

            with clear_tenant_context():
                candidate_ref = self._artifact_store.put_json(
                    payload,
                    _measurement_root_put_options(fabric_fetch_ref=fabric_fetch_ref),
                    canon.CanonSpec(forbid_floats=False),
                    return_selected_profile=True,
                )
            if candidate_ref.manifest_profile_sha256 is None:
                raise ValueError("measurement_root_selected_profile_missing")
            return candidate_ref

        from polisyos.runtime.http.services.control.artifacts import (
            write_authority_artifact,
        )

        opts, identity = _measurement_root_authority_configuration(
            payload,
            fabric_fetch_ref=fabric_fetch_ref,
            source_checked_at=source_checked_at,
            execution_scope_binding=execution_scope_binding,
        )
        result = write_authority_artifact(
            self._artifact_store,
            payload,
            opts,
            **identity,
            canon_spec=canon.CanonSpec(forbid_floats=False),
        )
        if result.cas_ref.manifest_profile_sha256 is None:
            raise ValueError("measurement_root_selected_profile_missing")
        return result.cas_ref


def _measurement_root_authority_configuration(
    payload: dict[str, Any],
    *,
    fabric_fetch_ref: artifacts.ArtifactRef | None,
    source_checked_at: datetime | None,
    execution_scope_binding: MeasurementRootExecutionBinding,
) -> tuple[artifacts.PutOptions, dict[str, Any]]:
    """Build one identity for the existing writer and strict current reader."""

    execution_scope_binding = _require_measurement_root_execution_binding(execution_scope_binding)
    admission = execution_scope_binding.admission
    job = admission.job
    scope = admission.scope
    schema_name = (
        FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION
        if fabric_fetch_ref is not None
        else WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION
    )
    schema_epoch = "v2" if fabric_fetch_ref is not None else "v1"
    source_refs = (str(fabric_fetch_ref.artifact_id),) if fabric_fetch_ref is not None else ()
    generated_at = (
        (source_checked_at or _utc_now()).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    opts = _measurement_root_put_options(fabric_fetch_ref=fabric_fetch_ref)
    digest = gy_content_hash(payload).split(":")[-1]
    closure_id = (
        f"control-job:{job.job_id}:attempt:{admission.attempt}:measurement-root:{digest[:16]}"
    )
    identity = {
        "evidence_id": f"gy-measurement-root-{digest[:16]}",
        "evidence_class": "authority_bearing",
        "authority_role": "producer_authority",
        "provenance_kind": "runtime_emitted",
        "owner": "team-runtime-quality",
        "reader_contract": schema_name,
        "reader_contract_version": schema_epoch,
        "tenant_id": scope.tenant_id,
        "cell_id": scope.cell_id,
        "run_id": job.run_id,
        "job_id": job.job_id,
        "trace_id": f"trace-control-job-{job.job_id}-attempt-{admission.attempt}",
        "span_id": f"span-measurement-root-{digest[:16]}",
        "parent_span_id": None,
        "requested_execution_profile": (job.requested_execution_profile),
        "effective_execution_profile": job.effective_execution_profile,
        "phase": "GY-D1" if fabric_fetch_ref is not None else "GY-F2",
        "generated_at": generated_at,
        "as_of_time": generated_at,
        "same_input_closure": {
            "closure_id": closure_id,
            "status": "closed",
            "run_id": job.run_id,
            "job_id": job.job_id,
            "tenant_id": scope.tenant_id,
            "cell_id": scope.cell_id,
            "evidence_input_refs": source_refs,
        },
        "input_refs": list(source_refs),
        "effective_mode_ref": "gy-fabric-measurement-runtime"
        if fabric_fetch_ref is not None
        else "gy-slice0-runtime",
        "validation_status": "pass",
        "blocking_status": "non_blocking",
        "governance": {
            "classification": "internal",
            "authority_boundary": "measurement_root",
            "pii": "secret_pii_scanned",
            "retention_policy": "policy_design_case_generated_artifact",
            "review_status": "runtime_generated",
            "override_policy": "no_override",
            "approval_policy": "not_publication_authority",
        },
        "redaction_policy_ref": "polisyos.core.llm.sanitization.v1",
    }
    return opts, identity


@dataclass(frozen=True)
class _FabricMeasurementProblemScope:
    fixture_id: str
    construct_scope_query: str
    jurisdiction: str
    population: str
    time_horizon: str


def build_fabric_measurement_requirement(
    *,
    catalog: read_api.catalog.DatasetCatalogGraph,
    catalog_binding: read_api.catalog.CatalogFetchBinding,
    design_problem: DesignProblem,
) -> DataRequirementSpec:
    """Derive the existing source contract from the actual target and request.

    Request scope is explicit: the complete problem statement, declared region,
    stakeholder names, and data time are preserved without inferred authority.
    Catalog coverage, variables, license, quality, and source-registry values
    come from their existing owners. Missing source facts remain missing.
    """

    if not isinstance(catalog, read_api.catalog.DatasetCatalogGraph):
        raise FabricMeasurementRootBindingError("measurement_root_catalog_not_established")
    binding = read_api.catalog.DatasetCatalogGraph.verify_fetch_binding(catalog, catalog_binding)
    target = binding.target
    selected = read_api.catalog.DatasetCatalogGraph.get_dataset(catalog, target.catalog_dataset_id)
    if selected is None:
        raise FabricMeasurementRootBindingError("measurement_root_catalog_target_missing")
    distributions = [
        row.model_dump(mode="json")
        for row in (
            read_api.catalog.DatasetCatalogGraph.get_distributions(
                catalog, target.catalog_dataset_id
            )
        )
        if row.id == target.distribution_id
    ]
    if len(distributions) != 1:
        raise FabricMeasurementRootBindingError("measurement_root_distribution_not_established")
    scope = _FabricMeasurementProblemScope(
        fixture_id=design_problem.design_problem_id,
        construct_scope_query=design_problem.problem_statement,
        jurisdiction=design_problem.jurisdiction_time.region,
        population="; ".join(row.name for row in design_problem.stakeholders),
        time_horizon=design_problem.jurisdiction_time.data_time,
    )
    requirement, _source = source_requirement_for_catalog_binding(
        manifest=scope,
        selected=selected,
        distributions=distributions,
        connector_type=target.connector_id,
    )
    return requirement


def _validate_fabric_measurement_source_selection(
    *,
    catalog: read_api.catalog.DatasetCatalogGraph,
    catalog_binding: read_api.catalog.CatalogFetchBinding,
    connector_id: str,
    profile_id: str,
    providers: RetrievalProviders,
) -> str:
    """Rejoin the selected Catalog source, profile, and connector identities."""

    target = catalog_binding.target
    if (
        type(catalog_binding) is not read_api.catalog.CatalogFetchBinding
        or not connector_id
        or not profile_id
        or catalog_binding.connector_id != connector_id
        or catalog_binding.profile_id != profile_id
        or target.connector_id != connector_id
        or target.profile_id != profile_id
    ):
        raise FabricMeasurementRootBindingError("measurement_root_source_selection_mismatch")
    selected = catalog.get_dataset(target.catalog_dataset_id)
    source_id = str(getattr(selected, "source", "") or "").strip()
    if selected is None or not source_id:
        raise FabricMeasurementRootBindingError("measurement_root_source_id_not_established")
    try:
        source_entry = read_api.catalog.load_catalog_source_registry().source_by_id(source_id)
    except (AttributeError, ImportError, OSError, TypeError, ValueError) as exc:
        raise FabricMeasurementRootBindingError(
            "measurement_root_source_registry_not_established"
        ) from exc
    profile = providers.profiles.get(profile_id)
    if (
        source_entry is None
        or not source_entry.enabled
        or source_entry.source_id != source_id
        or source_entry.connector_id != connector_id
        or source_entry.profile_id != profile_id
        or profile is None
        or profile.profile_id != profile_id
        or profile.connector_family != source_entry.family
    ):
        raise FabricMeasurementRootBindingError("measurement_root_source_profile_not_current")
    return source_id


def _validate_fabric_measurement_observation_rows(
    data: object,
    *,
    contract: object,
    requirement: DataRequirementSpec,
    need: object,
    request_dataset_id: str,
) -> tuple[str, ...]:
    """Check declared annual country observation roles against all returned rows."""

    import pandas as pd
    import pyarrow as pa

    from polisyos.fabric import ConnectorSchemaContract
    from polisyos.fabric.connectors import normalize_unit_id
    from polisyos.ir import TimeFrequency

    if type(contract) is not ConnectorSchemaContract:
        raise FabricMeasurementRootBindingError("measurement_requirement_contract_unresolved")
    roles = contract.measurement_observation_roles
    schema = contract.connector_schema
    geography_field = schema.geo_dimension
    time_field = schema.time_dimension
    if (
        roles is None
        or geography_field is None
        or time_field is None
        or schema.time_granularity is None
        or schema.time_granularity.value != "annual"
        or requirement.scope.time_role != roles.time_role
        or roles.period_basis != "calendar_year"
        or getattr(need, "granularity", None) not in {"annual", TimeFrequency.YEAR.value}
    ):
        raise FabricMeasurementRootBindingError(
            "measurement_requirement_observation_roles_unresolved"
        )
    required_unit = None
    scope_profile = requirement.metadata.get("scope_profile")
    if isinstance(scope_profile, Mapping) and scope_profile.get("candidate_occurrence") is not None:
        from polisyos.data_requirement import verify_candidate_scope_occurrence_profile

        try:
            occurrence = verify_candidate_scope_occurrence_profile(scope_profile)
        except (TypeError, ValueError) as exc:
            raise FabricMeasurementRootBindingError(
                "measurement_requirement_scope_occurrence_invalid"
            ) from exc
        if occurrence is None:
            raise FabricMeasurementRootBindingError(
                "measurement_requirement_scope_occurrence_invalid"
            )
        period_basis = occurrence.period_basis
        if (
            period_basis is not None
            and "_".join(period_basis.casefold().split()) != roles.period_basis
        ):
            raise FabricMeasurementRootBindingError("measurement_requirement_period_basis_mismatch")
        if occurrence.measurement_unit is not None:
            required_unit = normalize_unit_id(occurrence.measurement_unit)

    if isinstance(data, pd.DataFrame):
        rows = data.to_dict(orient="records")
    elif isinstance(data, pa.Table):
        rows = data.to_pylist()
    elif isinstance(data, (list, tuple)):
        rows = list(data)
    else:
        raise FabricMeasurementRootBindingError("measurement_requirement_rows_unresolved")
    geography = str(getattr(need, "geography", "") or "").strip()
    start = str(getattr(need, "time_start", "") or "").strip()
    end = str(getattr(need, "time_end", "") or "").strip()
    metric = str(getattr(need, "metric", "") or "").strip()
    country = read_api.catalog.normalize_country_code(geography)
    if not rows or not country or not start or not end or not metric:
        raise FabricMeasurementRootBindingError("measurement_requirement_scope_unresolved")

    def boundary_for(value: str, *, start_boundary: bool) -> date:
        try:
            if len(value) == 4 and value.isdigit():
                return date(int(value), 1, 1) if start_boundary else date(int(value), 12, 31)
            return date.fromisoformat(value)
        except (TypeError, ValueError) as exc:
            raise FabricMeasurementRootBindingError(
                "measurement_requirement_time_unresolved"
            ) from exc

    start_date = boundary_for(start, start_boundary=True)
    end_date = boundary_for(end, start_boundary=False)
    if start_date > end_date:
        raise FabricMeasurementRootBindingError("measurement_requirement_time_order_invalid")
    if (start_date.month, start_date.day) != (1, 1) or (end_date.month, end_date.day) != (12, 31):
        raise FabricMeasurementRootBindingError(
            "measurement_requirement_partial_year_not_established"
        )
    first, last = start_date.year, end_date.year
    expected_metric = (
        metric if roles.metric_value_source == "catalog_metric_id" else request_dataset_id
    )
    if not expected_metric:
        raise FabricMeasurementRootBindingError("measurement_requirement_metric_unresolved")
    values_by_year: dict[int, bool] = {}
    source_units: set[str] = set()
    declared_unit = schema.get_field(roles.value_field).unit
    if declared_unit is not None:
        source_units.add(normalize_unit_id(declared_unit.unit_id))
    unit_missing = False
    for row in rows:
        if not isinstance(row, Mapping):
            raise FabricMeasurementRootBindingError("measurement_requirement_rows_unresolved")
        raw_geography = row.get(geography_field)
        if not isinstance(raw_geography, str):
            raise FabricMeasurementRootBindingError("measurement_requirement_geography_unresolved")
        normalized_raw = raw_geography.strip().upper()
        expected_code_width = 2 if roles.geography_code_system == "iso3166_alpha2" else 3
        if len(normalized_raw) != expected_code_width:
            raise FabricMeasurementRootBindingError("measurement_requirement_geography_unresolved")
        if read_api.catalog.normalize_country_code(normalized_raw) != country:
            raise FabricMeasurementRootBindingError("measurement_requirement_scope_mismatch")
        if row.get(roles.metric_field) != expected_metric:
            raise FabricMeasurementRootBindingError("measurement_requirement_metric_mismatch")
        time_value = row.get(time_field)
        if isinstance(time_value, bool):
            raise FabricMeasurementRootBindingError("measurement_requirement_scope_mismatch")
        try:
            year = int(str(time_value))
        except (TypeError, ValueError) as exc:
            raise FabricMeasurementRootBindingError(
                "measurement_requirement_scope_mismatch"
            ) from exc
        if not first <= year <= last or year in values_by_year:
            raise FabricMeasurementRootBindingError("measurement_requirement_scope_mismatch")
        value = row.get(roles.value_field)
        try:
            valid_value = not isinstance(value, bool) and math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            valid_value = False
        values_by_year[year] = valid_value
        if roles.population_field is not None:
            population = row.get(roles.population_field)
            if not isinstance(population, str) or population != requirement.scope.population:
                raise FabricMeasurementRootBindingError(
                    "measurement_requirement_population_mismatch"
                )
        if roles.unit_field is not None:
            raw_unit = row.get(roles.unit_field)
            if raw_unit in (None, ""):
                unit_missing = True
            elif not isinstance(raw_unit, str):
                raise FabricMeasurementRootBindingError("measurement_requirement_unit_unresolved")
            else:
                normalized_unit = normalize_unit_id(raw_unit)
                if not normalized_unit:
                    unit_missing = True
                else:
                    source_units.add(normalized_unit)
        elif declared_unit is None:
            unit_missing = True
    if len(source_units) > 1 or (
        required_unit is not None and source_units and required_unit not in source_units
    ):
        raise FabricMeasurementRootBindingError("measurement_requirement_unit_mismatch")
    required_years = last - first + 1
    completeness = sum(values_by_year.values()) / required_years
    if (
        completeness < requirement.quality_minima.min_completeness
        or 1.0 - completeness > requirement.missingness_tolerance
    ):
        raise FabricMeasurementRootBindingError("measurement_requirement_coverage_incomplete")
    limitations = [
        "source_role_declarations_are_not_source_truth",
        "model_port_representation_binding_not_established",
        "model_port_unit_binding_not_established",
        "model_port_period_basis_binding_not_established",
    ]
    if roles.population_field is None:
        limitations.append("measurement_population_not_established")
    if unit_missing:
        limitations.append("measurement_source_unit_not_established")
    return tuple(limitations)


def _measurement_fetch_result_is_complete(
    result: FetchResult[Any],
    *,
    expected_row_count: int | None = None,
    decoded_row_count: int | None = None,
) -> bool:
    """Require one bounded measurement result to be a complete, consistent page."""

    row_count = result.row_count
    return (
        row_count > 0
        and not result.has_more
        and result.next_page_token is None
        and (result.total_count is None or result.total_count == row_count)
        and (expected_row_count is None or row_count == expected_row_count)
        and (decoded_row_count is None or row_count == decoded_row_count)
    )


def _fabric_measurement_payload(
    resolved: ResolvedFabricFetch,
    *,
    catalog: read_api.catalog.DatasetCatalogGraph,
    design_problem: DesignProblem,
    source_requirement: DataRequirementSpec,
    providers: RetrievalProviders,
    allow_historical_wdi: bool = False,
) -> FabricMeasurementRootPayload:
    """Recompute the bounded observation predicate from the entire fetched payload."""

    import pandas as pd
    import pyarrow as pa

    if resolved.source_agreement != "recomputed":
        raise FabricMeasurementRootBindingError("measurement_root_source_agreement_not_established")
    result = resolved.result
    data = result.data
    if isinstance(data, pd.DataFrame):
        rows = data.to_dict(orient="records")
    elif isinstance(data, pa.Table):
        rows = data.to_pylist()
    else:
        rows = data
    if (
        not isinstance(rows, (list, tuple))
        or not rows
        or any(not isinstance(row, Mapping) or not row for row in rows)
    ):
        raise FabricMeasurementRootBindingError("measurement_root_observations_not_established")
    if not _measurement_fetch_result_is_complete(
        result,
        decoded_row_count=len(rows),
    ):
        raise FabricMeasurementRootBindingError("measurement_root_full_fetch_not_established")
    pending = list(rows)
    while pending:
        value = pending.pop()
        if isinstance(value, Mapping):
            if value.get("not_observations") is True:
                raise FabricMeasurementRootBindingError(
                    "measurement_root_explicit_non_observations"
                )
            pending.extend(value.values())
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
    scan = scan_secret_and_pii(
        rows,
        scope="DAG bundles",
        artifact_ref_or_route="gy-measurement-root://fabric-fetch",
        redact=False,
        block_on_findings=True,
    )
    if scan.has_findings:
        raise FabricMeasurementRootBindingError("measurement_root_observations_secret_pii_blocked")
    expected = build_fabric_measurement_requirement(
        catalog=catalog,
        catalog_binding=resolved.catalog_binding,
        design_problem=design_problem,
    )
    if source_requirement != expected:
        raise FabricMeasurementRootBindingError("measurement_root_source_requirement_mismatch")
    _validate_fabric_measurement_source_selection(
        catalog=catalog,
        catalog_binding=resolved.catalog_binding,
        connector_id=resolved.used_plan.connector_id,
        profile_id=resolved.used_plan.profile_id,
        providers=providers,
    )
    if DataRequirementAdmissionGate().evaluate(source_requirement).status != "applicable":
        raise FabricMeasurementRootBindingError("measurement_root_source_requirement_not_admitted")
    from polisyos.fabric.connectors.registry import ConnectorRegistry

    if not isinstance(providers.registry, ConnectorRegistry):
        raise FabricMeasurementRootBindingError("measurement_root_contract_owner_not_established")
    contract_validation = providers.registry.validate_fetch_result(
        connector_id=resolved.used_plan.connector_id,
        dataset_id=resolved.used_plan.dataset_id,
        result=resolved.replayed_result,
    )
    if (
        contract_validation.errors
        or contract_validation.contract_id is None
        or contract_validation.contract_version is None
        or contract_validation.contract_content_hash is None
    ):
        raise FabricMeasurementRootBindingError("measurement_root_fetch_contract_not_admitted")
    contract, contract_revision = providers.registry.resolve_schema_contract(
        connector_id=resolved.used_plan.connector_id,
        dataset_id=resolved.used_plan.dataset_id,
    )
    historical_wdi = (
        contract is not None
        and contract.connector_id == "worldbank.wdi"
        and contract.contract_id == "worldbank.wdi.generic"
        and contract.content_hash == _LEGACY_WDI_GENERIC_CONTRACT_CONTENT_HASH
        and contract.measurement_observation_roles is None
    )
    if (
        contract is None
        or (
            contract.measurement_observation_roles is None
            and not (allow_historical_wdi and historical_wdi)
        )
        or contract.contract_id != contract_validation.contract_id
        or contract.content_hash != contract_validation.contract_content_hash
        or str(contract.schema_version) != contract_validation.contract_version
    ):
        raise FabricMeasurementRootBindingError(
            "measurement_root_observation_roles_not_established"
        )
    current_contract, current_revision = providers.registry.resolve_schema_contract(
        connector_id=resolved.used_plan.connector_id,
        dataset_id=resolved.used_plan.dataset_id,
    )
    if current_revision != contract_revision or current_contract != contract:
        raise FabricMeasurementRootBindingError("measurement_root_contract_changed")
    if (
        resolved.replayed_result.completeness < source_requirement.quality_minima.min_completeness
        or 1.0 - resolved.replayed_result.completeness > source_requirement.missingness_tolerance
    ):
        raise FabricMeasurementRootBindingError("measurement_root_source_completeness_not_admitted")
    return FabricMeasurementRootPayload(
        design_problem=design_problem,
        source_requirement=source_requirement,
        fetch_receipt_ref=resolved.fetch_receipt_ref,
        payload_ref=resolved.payload_ref,
        catalog_binding_ref=resolved.catalog_binding_ref,
        source_agreement_checked_at=resolved.checked_at,
        connector_contract_id=contract_validation.contract_id,
        connector_contract_version=contract_validation.contract_version,
        connector_contract_content_hash=contract_validation.contract_content_hash,
        observed_row_count=result.row_count,
    )


def _fabric_measurement_envelope(
    payload: FabricMeasurementRootPayload,
    payload_ref: str,
    *,
    payload_manifest_profile_sha256: str | None = None,
    execution_scope_binding: MeasurementRootExecutionBinding | None = None,
) -> ArtifactEnvelope:
    digest = payload_ref.split(":", 1)[1]
    values = payload.model_dump(mode="json")
    root = ArtifactRef.from_payload(
        artifact_id=f"measurement-root-{digest}",
        artifact_type="MeasurementRoot",
        payload=values,
        schema_ref=FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION,
        uri=f"cas://{payload_ref}",
        version="v2",
    )
    source = ArtifactRef(
        artifact_id=f"fabric-fetch-{payload.fetch_receipt_ref.artifact_id.hex}",
        artifact_type="FabricFetchReceipt",
        content_hash=str(payload.fetch_receipt_ref.artifact_id),
        schema_ref="polisyos.fabric.fetch_receipt.v1",
        uri=f"cas://{payload.fetch_receipt_ref.artifact_id}",
        version="v1",
    )
    return ArtifactEnvelope(
        ref=ArtifactRef.from_payload(
            artifact_id=f"base-dataset-{digest}",
            artifact_type="BaseDataset",
            payload=values,
            schema_ref=FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION,
            uri=f"cas://{payload_ref}",
            version="v2",
        ),
        payload_ref=payload_ref,
        payload_manifest_profile_sha256=payload_manifest_profile_sha256,
        payload_schema_ref=FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION,
        lifecycle_state="shadow",
        created_by={
            "kind": "producer",
            "component": ("polisyos.runtime.quality.data_forge_binding.MeasurementRootProducer"),
        },
        producer_operation={
            "invocation_id": f"invoke-fabric-bind-{digest}",
            "operation_id": "fabric.bind.measurement_root",
            "operation_version": "v2",
        },
        input_artifacts=[source],
        producer_roots=[root],
        obligations=_measurement_root_scope_obligation(execution_scope_binding),
    )


def resolve_fabric_measurement_root(
    *,
    store: artifacts.ArtifactStore,
    source_artifact_id: str,
    manifest_profile_sha256: str | None,
    catalog: read_api.catalog.DatasetCatalogGraph,
    providers: RetrievalProviders | None = None,
    execution_scope_binding: MeasurementRootExecutionBinding | None = None,
    replay_source: bool = True,
) -> ArtifactEnvelope:
    """Resolve source custody against an independent admitted job scope.

    ``replay_source=False`` is reserved for the ordinary N7 consumer after a
    selected, owner-bound snapshot has already been captured. It checks the
    immutable receipt, payload, current Catalog target, and source/profile
    selection without invoking the connector again. It does not establish
    current source agreement.
    """
    execution_scope_binding = _require_measurement_root_execution_binding(execution_scope_binding)

    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.fabric.retrieval.custody import (
        read_captured_fetch,
        resolve_persisted_fetch,
    )

    if manifest_profile_sha256 is None:
        raise FabricMeasurementRootBindingError("measurement_root_selected_profile_missing")
    store = _require_core_json_artifact_store(store)
    active_providers = providers or resolve_retrieval_providers()
    artifact_id = artifacts.ArtifactID(source_artifact_id)
    selected_ref = artifacts.ArtifactRef(
        artifact_id=artifact_id,
        kind="policyos.gy.measurement_root_payload",
        media_type="application/json",
        manifest_profile_sha256=manifest_profile_sha256,
    )
    manifest = contracts.epoch._preflight_core_manifest_profile(
        store=store,
        selector=selected_ref,
        expected_kind="policyos.gy.measurement_root_payload",
        expected_media_type="application/json",
        expected_schema=artifacts.SchemaInfo(
            name=FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION, version="v2"
        ),
        expected_canon=artifacts.CanonInfo(forbid_floats=False),
        require_selected_profile=True,
        expected_inputs=contracts.epoch._PayloadDerivedManifestInputClosure(
            "selected measurement-root payload", "ordered"
        ),
    )
    selected_profile = artifacts.artifact_manifest_profile_sha256(manifest)
    if selected_profile != manifest_profile_sha256:
        raise FabricMeasurementRootBindingError("measurement_root_selected_profile_mismatch")
    if (
        manifest.producer
        != artifacts.ProducerInfo(
            component="polisyos.runtime.quality.data_forge_binding.MeasurementRootProducer",
            version="2.0.0",
        )
        or manifest.env is not None
        or manifest.governance is not None
        or manifest.tenant_context is None
        or manifest.authority is None
    ):
        raise FabricMeasurementRootBindingError("measurement_root_source_manifest_invalid")
    if not store.verify(selected_ref).ok:
        raise FabricMeasurementRootBindingError("measurement_root_source_manifest_invalid")
    raw = store.get_bytes(selected_ref)
    if (
        store.get_manifest_by_profile(
            selected_ref.artifact_id,
            selected_ref.manifest_profile_sha256,
        )
        != manifest
    ):
        raise FabricMeasurementRootBindingError("measurement_root_source_manifest_invalid")
    payload = FabricMeasurementRootPayload.model_validate(
        load_core_json_artifact(
            store,
            selected_ref,
            raw_payload_bytes=raw,
            manifest_profile_sha256=manifest_profile_sha256,
        )
    )
    expected_inputs = [
        artifacts.input_ref_from_artifact_ref(payload.fetch_receipt_ref, role="fabric_fetch")
    ]
    authority, closure = manifest.authority, manifest.same_input_closure
    if (
        not store.verify(selected_ref).ok
        or hashlib.sha256(raw).hexdigest() != artifact_id.hex
        or manifest.artifact_id != artifact_id
        or manifest.kind != "policyos.gy.measurement_root_payload"
        or manifest.media_type != "application/json"
        or manifest.byte_size != len(raw)
        or manifest.artifact_schema
        != artifacts.SchemaInfo(name=FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION, version="v2")
        or manifest.canon != artifacts.CanonInfo(forbid_floats=False)
        or manifest.inputs != expected_inputs
        or manifest.producer
        != artifacts.ProducerInfo(
            component="polisyos.runtime.quality.data_forge_binding.MeasurementRootProducer",
            version="2.0.0",
        )
        or manifest.env is not None
        or manifest.governance is not None
        or manifest.tenant_context is None
        or (manifest.tenant_context.tenant_id != execution_scope_binding.admission.scope.tenant_id)
        or (manifest.tenant_context.cell_id != execution_scope_binding.admission.scope.cell_id)
        or closure is None
        or closure.status != "closed"
        or closure.run_id != execution_scope_binding.admission.job.run_id
        or closure.job_id != execution_scope_binding.admission.job.job_id
        or closure.tenant_id != execution_scope_binding.admission.scope.tenant_id
        or closure.cell_id != execution_scope_binding.admission.scope.cell_id
        or closure.evidence_input_refs != (str(payload.fetch_receipt_ref.artifact_id),)
        or authority is None
        or authority.payload_sha256 != artifact_id.hex
        or authority.manifest_ref != f"cas-manifest://{artifact_id}"
        or manifest.integrity.sha256 != artifact_id.hex
        or manifest.integrity.optional is not None
        or manifest.warnings != []
    ):
        raise FabricMeasurementRootBindingError("measurement_root_source_manifest_invalid")
    from polisyos.runtime.http.services.control.artifacts import (
        AuthorityArtifactIdentityContext,
        verify_runtime_authority_artifact_identity,
    )
    from polisyos.runtime.quality.authority import (
        EvidenceAuthorityEnvelope,
        GovernanceMetadata,
        SameInputClosure,
    )

    authority_envelope_ref = artifacts.resolve_authority_envelope_ref(store, authority)
    authority_envelope_manifest = contracts.epoch._preflight_core_manifest_profile(
        store=store,
        selector=authority_envelope_ref,
        expected_kind=artifacts.AUTHORITY_ENVELOPE_ARTIFACT_KIND,
        expected_media_type="application/json",
        expected_schema=artifacts.SchemaInfo(
            name=artifacts.AUTHORITY_ENVELOPE_SCHEMA_NAME,
            version=artifacts.AUTHORITY_ENVELOPE_SCHEMA_VERSION,
        ),
        expected_canon=manifest.canon,
        expected_inputs=contracts.epoch._ExactManifestInputClosure(
            (
                artifacts.input_ref_from_artifact_ref(
                    payload.fetch_receipt_ref,
                    role="fabric_fetch",
                ),
            )
        ),
        require_selected_profile=False,
    )
    if not store.verify(authority_envelope_ref).ok:
        raise ValueError("measurement_root_authority_envelope_integrity_invalid")
    authority_envelope_raw = store.get_bytes(authority_envelope_ref)
    if store.get_manifest(authority_envelope_ref) != authority_envelope_manifest:
        raise ValueError("measurement_root_authority_envelope_integrity_invalid")
    emitted_authority = EvidenceAuthorityEnvelope.model_validate(
        load_core_json_artifact(
            store,
            authority_envelope_ref,
            raw_payload_bytes=authority_envelope_raw,
        )
    )
    opts, identity = _measurement_root_authority_configuration(
        payload.model_dump(mode="json"),
        fabric_fetch_ref=payload.fetch_receipt_ref,
        source_checked_at=payload.source_agreement_checked_at,
        execution_scope_binding=execution_scope_binding,
    )
    identity["same_input_closure"] = SameInputClosure.model_validate(identity["same_input_closure"])
    identity["governance"] = GovernanceMetadata.model_validate(identity["governance"])
    identity["input_refs"] = tuple(identity["input_refs"])
    context = AuthorityArtifactIdentityContext(
        **identity,
        manifest_inputs=tuple(opts.inputs or ()),
        manifest_governance=opts.governance,
        manifest_canon=opts.canon,
        # This pointer is not trusted: the shared owner recomputes the complete
        # attestation payload from the expected context and checks its CAS bytes.
        attestation_ref=emitted_authority.attestation_ref,
    )
    verify_runtime_authority_artifact_identity(
        store,
        artifact_id=selected_ref,
        opts=opts,
        expected_context=context,
    )
    if replay_source:
        resolved = resolve_persisted_fetch(
            store=store,
            fetch_receipt_ref=payload.fetch_receipt_ref,
            catalog=catalog,
            providers=active_providers,
        )
        if payload.source_agreement_checked_at > resolved.checked_at:
            raise FabricMeasurementRootBindingError("measurement_root_verification_time_in_future")
        expected = _fabric_measurement_payload(
            resolved,
            catalog=catalog,
            design_problem=payload.design_problem,
            source_requirement=payload.source_requirement,
            providers=active_providers,
            allow_historical_wdi=(
                payload.connector_contract_id == "worldbank.wdi.generic"
                and payload.connector_contract_content_hash
                == _LEGACY_WDI_GENERIC_CONTRACT_CONTENT_HASH
            ),
        )
        # Replay establishes current agreement. Preserve the earlier check time
        # as the root's emission record, never as historical transport proof.
        expected = expected.model_copy(
            update={"source_agreement_checked_at": payload.source_agreement_checked_at}
        )
        if payload != expected:
            raise FabricMeasurementRootBindingError("measurement_root_fabric_projection_mismatch")
    else:
        captured = read_captured_fetch(
            store=store,
            fetch_receipt_ref=payload.fetch_receipt_ref,
            catalog=catalog,
        )
        receipt = captured.receipt
        if (
            captured.fetch_receipt_ref != payload.fetch_receipt_ref
            or captured.payload_ref != payload.payload_ref
            or captured.catalog_binding_ref != payload.catalog_binding_ref
            or not _measurement_fetch_result_is_complete(
                receipt.result,
                expected_row_count=payload.observed_row_count,
            )
        ):
            raise FabricMeasurementRootBindingError("measurement_root_fetch_projection_mismatch")
        _validate_fabric_measurement_source_selection(
            catalog=catalog,
            catalog_binding=captured.catalog_binding,
            connector_id=receipt.used_plan.connector_id,
            profile_id=receipt.used_plan.profile_id,
            providers=active_providers,
        )
        expected_requirement = build_fabric_measurement_requirement(
            catalog=catalog,
            catalog_binding=captured.catalog_binding,
            design_problem=payload.design_problem,
        )
        if payload.source_requirement != expected_requirement:
            raise FabricMeasurementRootBindingError("measurement_root_source_requirement_mismatch")
    return _fabric_measurement_envelope(
        payload,
        source_artifact_id,
        payload_manifest_profile_sha256=manifest_profile_sha256,
        execution_scope_binding=execution_scope_binding,
    )


@dataclass(frozen=True)
class ResolvedMeasurementRootEvidence:
    """Replay-verified custody refs accepted by the substrate handoff."""

    envelope: ArtifactEnvelope
    payload: FabricMeasurementRootPayload
    measurement_root_ref: artifacts.ArtifactRef
    fetch_receipt_ref: artifacts.ArtifactRef
    catalog_binding_ref: artifacts.ArtifactRef
    evidence_fingerprint: str


def _measurement_root_evidence_fingerprint(
    *,
    envelope: ArtifactEnvelope,
    payload: FabricMeasurementRootPayload,
    measurement_root_ref: artifacts.ArtifactRef,
    fetch_receipt_ref: artifacts.ArtifactRef,
    catalog_binding_ref: artifacts.ArtifactRef,
) -> str:
    """Derive one deterministic fingerprint for the complete evidence seam."""

    payload_projection = payload.model_dump(mode="json")
    return gy_content_hash(
        {
            "canonical_envelope": envelope.model_dump(mode="json"),
            "resolved_payload": payload_projection,
            "resolved_payload_content_hash": gy_content_hash(payload_projection),
            "measurement_root_ref": measurement_root_ref.model_dump(mode="json"),
            "fetch_receipt_ref": fetch_receipt_ref.model_dump(mode="json"),
            "catalog_binding_ref": catalog_binding_ref.model_dump(mode="json"),
            "store_bound": {
                "root_payload_ref": envelope.payload_ref,
                "root_content_hash": envelope.ref.content_hash,
                "payload_schema_ref": envelope.payload_schema_ref,
            },
        }
    )


def _validate_resolved_measurement_root_evidence(
    evidence: ResolvedMeasurementRootEvidence,
    *,
    store: _MeasurementRootEvidenceStore,
    execution_scope_binding: MeasurementRootExecutionBinding | None = None,
) -> None:
    """Recheck evidence against persisted root bytes and admitted execution scope.

    The resolver owns source replay. This fresh persistence check does not replay
    providers; it re-reads the root bytes and authority manifest, then verifies
    the selected envelope, attestation, and event against the same admission.
    """

    if not isinstance(evidence, ResolvedMeasurementRootEvidence):
        raise FabricMeasurementRootBindingError("measurement_root_evidence_invalid")
    if not isinstance(evidence.envelope, ArtifactEnvelope) or not isinstance(
        evidence.payload, FabricMeasurementRootPayload
    ):
        raise FabricMeasurementRootBindingError("measurement_root_evidence_invalid")
    if (
        evidence.envelope.ref.artifact_type != "BaseDataset"
        or evidence.envelope.ref.schema_ref != FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION
        or not isinstance(evidence.envelope.payload_ref, str)
        or not evidence.envelope.payload_ref.startswith("sha256:")
    ):
        raise FabricMeasurementRootBindingError("measurement_root_evidence_invalid")
    binding = _require_measurement_root_execution_binding(execution_scope_binding)
    try:
        if evidence.envelope.payload_manifest_profile_sha256 is None:
            raise FabricMeasurementRootBindingError("measurement_root_selected_profile_missing")
        expected_envelope = _fabric_measurement_envelope(
            evidence.payload,
            evidence.envelope.payload_ref,
            payload_manifest_profile_sha256=evidence.envelope.payload_manifest_profile_sha256,
            execution_scope_binding=binding,
        )
        expected_payload_id = artifacts.ArtifactID(evidence.envelope.payload_ref)
        expected_payload_ref = artifacts.ArtifactRef(
            artifact_id=expected_payload_id,
            kind="policyos.gy.measurement_root_payload",
            media_type="application/json",
            manifest_profile_sha256=evidence.envelope.payload_manifest_profile_sha256,
        )
        if evidence.measurement_root_ref != expected_payload_ref:
            raise FabricMeasurementRootBindingError("measurement_root_payload_ref_mismatch")
        opts, identity = _measurement_root_authority_configuration(
            evidence.payload.model_dump(mode="json"),
            fabric_fetch_ref=evidence.fetch_receipt_ref,
            source_checked_at=evidence.payload.source_agreement_checked_at,
            execution_scope_binding=binding,
        )
        if opts.schema is None or opts.canon is None:
            raise ValueError("measurement-root producer profile is incomplete")
        manifest = contracts.epoch._preflight_core_manifest_profile(
            store=store,
            selector=expected_payload_ref,
            expected_kind="policyos.gy.measurement_root_payload",
            expected_media_type="application/json",
            expected_schema=opts.schema,
            expected_canon=opts.canon,
            require_selected_profile=True,
            expected_inputs=contracts.epoch._ExactManifestInputClosure(tuple(opts.inputs or ())),
        )
        verification = store.verify(expected_payload_ref)
        if not verification.ok:
            raise ValueError(verification.error or "measurement-root artifact verification failed")
        stored_payload = FabricMeasurementRootPayload.model_validate(
            canon.from_canonical_bytes(store.get_bytes(expected_payload_ref))
        )
        if stored_payload != evidence.payload:
            raise ValueError("measurement-root persisted payload differs from resolved evidence")
        if store.get_manifest(expected_payload_ref) != manifest:
            raise ValueError("measurement-root manifest changed after profile preflight")
        if manifest.authority is None:
            raise ValueError("measurement-root authority manifest is missing")
        from polisyos.runtime.http.services.control.artifacts import (
            AuthorityArtifactIdentityContext,
            verify_runtime_authority_artifact_identity,
        )
        from polisyos.runtime.quality.authority import (
            EvidenceAuthorityEnvelope,
            GovernanceMetadata,
            SameInputClosure,
        )

        authority_envelope_ref = artifacts.resolve_authority_envelope_ref(store, manifest.authority)
        authority_envelope_manifest = contracts.epoch._preflight_core_manifest_profile(
            store=store,
            selector=authority_envelope_ref,
            expected_kind=artifacts.AUTHORITY_ENVELOPE_ARTIFACT_KIND,
            expected_media_type="application/json",
            expected_schema=artifacts.SchemaInfo(
                name=artifacts.AUTHORITY_ENVELOPE_SCHEMA_NAME,
                version=artifacts.AUTHORITY_ENVELOPE_SCHEMA_VERSION,
            ),
            expected_canon=opts.canon,
            expected_inputs=contracts.epoch._ExactManifestInputClosure(tuple(opts.inputs or ())),
            require_selected_profile=False,
        )
        authority_verification = store.verify(authority_envelope_ref)
        if not authority_verification.ok:
            raise ValueError("measurement-root authority envelope integrity invalid")
        authority_envelope_raw = store.get_bytes(authority_envelope_ref)
        if store.get_manifest(authority_envelope_ref) != authority_envelope_manifest:
            raise ValueError("measurement-root authority envelope manifest changed")
        emitted_authority = EvidenceAuthorityEnvelope.model_validate(
            canon.from_canonical_bytes(authority_envelope_raw)
        )
        identity["same_input_closure"] = SameInputClosure.model_validate(
            identity["same_input_closure"]
        )
        identity["governance"] = GovernanceMetadata.model_validate(identity["governance"])
        identity["input_refs"] = tuple(identity["input_refs"])
        expected_context = AuthorityArtifactIdentityContext(
            **identity,
            manifest_inputs=tuple(opts.inputs or ()),
            manifest_governance=opts.governance,
            manifest_canon=opts.canon,
            attestation_ref=emitted_authority.attestation_ref,
        )
        verify_runtime_authority_artifact_identity(
            store,
            artifact_id=expected_payload_ref,
            opts=opts,
            expected_context=expected_context,
        )
        expected_fetch_ref = evidence.payload.fetch_receipt_ref
        expected_catalog_ref = evidence.payload.catalog_binding_ref
    except FabricMeasurementRootBindingError:
        raise
    except (
        AttributeError,
        KeyError,
        OSError,
        TypeError,
        ValueError,
        RuntimeError,
    ) as exc:
        raise FabricMeasurementRootBindingError("measurement_root_evidence_invalid") from exc
    if expected_envelope.model_dump(mode="json") != evidence.envelope.model_dump(mode="json"):
        raise FabricMeasurementRootBindingError("measurement_root_evidence_projection_mismatch")
    if evidence.fetch_receipt_ref != expected_fetch_ref:
        raise FabricMeasurementRootBindingError("measurement_root_fetch_ref_mismatch")
    if evidence.catalog_binding_ref != expected_catalog_ref:
        raise FabricMeasurementRootBindingError("measurement_root_catalog_ref_mismatch")
    expected_fingerprint = _measurement_root_evidence_fingerprint(
        envelope=evidence.envelope,
        payload=evidence.payload,
        measurement_root_ref=evidence.measurement_root_ref,
        fetch_receipt_ref=evidence.fetch_receipt_ref,
        catalog_binding_ref=evidence.catalog_binding_ref,
    )
    if evidence.evidence_fingerprint != expected_fingerprint:
        raise FabricMeasurementRootBindingError("measurement_root_evidence_fingerprint_mismatch")


def _read_validated_measurement_snapshot_artifact(
    *,
    store: artifacts.CoreJSONArtifactStore,
    artifact_ref: artifacts.ArtifactRef,
    expected_kind: str,
    expected_media_type: str,
    expected_schema: artifacts.SchemaInfo,
    expected_producer: artifacts.ProducerInfo,
    expected_inputs: Sequence[artifacts.InputRef],
    expected_canon: artifacts.CanonInfo | None,
    require_selected_profile: bool = False,
) -> bytes:
    """Read one custody artifact with its immutable manifest contract enforced."""

    if (
        not isinstance(artifact_ref, artifacts.ArtifactRef)
        or artifact_ref.kind != expected_kind
        or artifact_ref.media_type != expected_media_type
    ):
        raise FabricMeasurementRootBindingError("measurement_root_snapshot_custody_invalid")
    if require_selected_profile and (
        artifact_ref.manifest_profile_sha256 is None
        or any(edge.manifest_profile_sha256 is None for edge in expected_inputs)
    ):
        raise FabricMeasurementRootBindingError("measurement_root_snapshot_profile_unverified")
    manifest = None
    if expected_media_type == "application/json":
        if expected_canon is None:
            raise FabricMeasurementRootBindingError("measurement_root_snapshot_profile_unverified")
        try:
            manifest = contracts.epoch._preflight_core_manifest_profile(
                store=store,
                selector=artifact_ref,
                expected_kind=expected_kind,
                expected_media_type=expected_media_type,
                expected_schema=expected_schema,
                expected_canon=expected_canon,
                expected_inputs=contracts.epoch._ExactManifestInputClosure(tuple(expected_inputs)),
                require_selected_profile=require_selected_profile,
            )
        except CanonicalProfileRefusalError as exc:
            raise FabricMeasurementRootBindingError(
                "measurement_root_snapshot_profile_unverified"
            ) from exc
    if require_selected_profile:
        selected_profile = artifact_ref.manifest_profile_sha256
        if selected_profile is None:
            raise FabricMeasurementRootBindingError("measurement_root_snapshot_profile_unverified")
        try:
            selected_manifest = store.get_manifest_by_profile(
                artifact_ref.artifact_id,
                selected_profile,
            )
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            raise FabricMeasurementRootBindingError(
                "measurement_root_snapshot_profile_unverified"
            ) from exc
        if manifest is not None and manifest != selected_manifest:
            raise FabricMeasurementRootBindingError("measurement_root_snapshot_profile_unverified")
        manifest = selected_manifest
    if manifest is not None and (
        manifest.artifact_id != artifact_ref.artifact_id
        or manifest.kind != expected_kind
        or manifest.media_type != expected_media_type
        or manifest.artifact_schema != expected_schema
        or manifest.producer != expected_producer
        or manifest.inputs != list(expected_inputs)
        or (
            require_selected_profile
            and artifacts.artifact_manifest_profile_sha256(manifest)
            != artifact_ref.manifest_profile_sha256
        )
    ):
        raise FabricMeasurementRootBindingError("measurement_root_snapshot_custody_invalid")
    try:
        verification = store.verify(artifact_ref)
        if not verification.ok:
            raise ValueError(verification.error or "artifact verification failed")
        raw = store.get_bytes(artifact_ref)
        if require_selected_profile:
            selected_profile = artifact_ref.manifest_profile_sha256
            if selected_profile is None:
                raise ValueError("selected manifest profile is required")
            observed_manifest = store.get_manifest_by_profile(
                artifact_ref.artifact_id,
                selected_profile,
            )
        else:
            observed_manifest = store.get_manifest(artifact_ref)
        if manifest is not None and observed_manifest != manifest:
            raise ValueError("manifest changed after Core profile preflight")
        manifest = observed_manifest
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        raise FabricMeasurementRootBindingError(
            "measurement_root_snapshot_custody_invalid"
        ) from exc
    if (
        manifest.artifact_id != artifact_ref.artifact_id
        or manifest.kind != expected_kind
        or manifest.media_type != expected_media_type
        or manifest.artifact_schema != expected_schema
        or manifest.producer != expected_producer
        or manifest.inputs != list(expected_inputs)
        or (
            require_selected_profile
            and artifacts.artifact_manifest_profile_sha256(manifest)
            != artifact_ref.manifest_profile_sha256
        )
    ):
        raise FabricMeasurementRootBindingError("measurement_root_snapshot_custody_invalid")
    if expected_media_type == "application/json":
        try:
            artifacts.read_core_json_artifact_bytes(store, artifact_ref, raw_payload_bytes=raw)
        except CanonicalProfileRefusalError as exc:
            raise FabricMeasurementRootBindingError(
                "measurement_root_snapshot_profile_unverified"
            ) from exc
    return raw


def persist_measurement_root_data_snapshot(
    *,
    store: artifacts.FileSystemCAS,
    evidence: ResolvedMeasurementRootEvidence,
    execution_scope_binding: MeasurementRootExecutionBinding | None = None,
) -> DataSnapshotRef:
    """Persist a Fabric DataSnapshot from replay-verified measurement evidence.

    The resolver has already replayed and content-bound the measurement root.
    This owner only rechecks that typed projection and current CAS custody
    before materializing the existing Fabric snapshot contract; it never
    replays the source again.
    """

    _validate_resolved_measurement_root_evidence(
        evidence,
        store=store,
        execution_scope_binding=execution_scope_binding,
    )

    from polisyos.core.contracts import (
        DataSnapshotOwnerBound,
        DataSnapshotRef,
        MeasurementRootDataSnapshotLineage,
    )
    from polisyos.fabric.retrieval.custody import FabricFetchReceipt

    payload_ref = evidence.payload.payload_ref
    fetch_receipt_ref = evidence.fetch_receipt_ref
    catalog_binding_ref = evidence.catalog_binding_ref
    fetch_producer = artifacts.ProducerInfo(
        component="polisyos.fabric.retrieval.executor.FetchExecutor",
        version="1.0.0",
    )
    measurement_root_producer = artifacts.ProducerInfo(
        component="polisyos.runtime.quality.data_forge_binding.MeasurementRootProducer",
        version="2.0.0",
    )

    receipt_raw = _read_validated_measurement_snapshot_artifact(
        store=store,
        artifact_ref=fetch_receipt_ref,
        expected_kind="fabric.fetch_receipt",
        expected_media_type="application/json",
        expected_schema=artifacts.SchemaInfo(
            name="polisyos.fabric.fetch_receipt.v1",
            version="1.0.0",
        ),
        expected_producer=fetch_producer,
        expected_inputs=(
            artifacts.input_ref_from_artifact_ref(payload_ref, role="fetched_payload"),
            artifacts.input_ref_from_artifact_ref(catalog_binding_ref, role="catalog_binding"),
        ),
        expected_canon=artifacts.CanonInfo.from_spec(
            canon.CanonSpec(forbid_floats=False, exclude_none=False)
        ),
        require_selected_profile=True,
    )
    try:
        receipt = FabricFetchReceipt.model_validate(canon.from_canonical_bytes(receipt_raw))
    except (TypeError, ValueError, RuntimeError) as exc:
        raise FabricMeasurementRootBindingError(
            "measurement_root_snapshot_custody_invalid"
        ) from exc
    if receipt.result.data != payload_ref or receipt.catalog_binding_ref != catalog_binding_ref:
        raise FabricMeasurementRootBindingError("measurement_root_snapshot_custody_invalid")

    payload_media_type = {
        "canonical_json": "application/json",
        "pandas_arrow_ipc": "application/vnd.apache.arrow.stream",
        "arrow_ipc": "application/vnd.apache.arrow.stream",
    }.get(receipt.payload_encoding)
    if payload_media_type is None:
        raise FabricMeasurementRootBindingError("measurement_root_snapshot_custody_invalid")
    _read_validated_measurement_snapshot_artifact(
        store=store,
        artifact_ref=payload_ref,
        expected_kind="fabric.fetch_payload",
        expected_media_type=payload_media_type,
        expected_schema=artifacts.SchemaInfo(
            name="polisyos.fabric.fetch_payload.v1",
            version="1.0.0",
        ),
        expected_producer=fetch_producer,
        expected_inputs=(),
        expected_canon=(
            artifacts.CanonInfo.from_spec(canon.CanonSpec(forbid_floats=False, exclude_none=False))
            if payload_media_type == "application/json"
            else None
        ),
        require_selected_profile=True,
    )
    _read_validated_measurement_snapshot_artifact(
        store=store,
        artifact_ref=evidence.measurement_root_ref,
        expected_kind="policyos.gy.measurement_root_payload",
        expected_media_type="application/json",
        expected_schema=artifacts.SchemaInfo(
            name=FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION,
            version="v2",
        ),
        expected_producer=measurement_root_producer,
        expected_inputs=(
            artifacts.input_ref_from_artifact_ref(fetch_receipt_ref, role="fabric_fetch"),
        ),
        expected_canon=_measurement_root_put_options(fabric_fetch_ref=fetch_receipt_ref).canon,
        require_selected_profile=True,
    )
    _read_validated_measurement_snapshot_artifact(
        store=store,
        artifact_ref=catalog_binding_ref,
        expected_kind="fabric.catalog_fetch_binding",
        expected_media_type="application/json",
        expected_schema=artifacts.SchemaInfo(
            name="polisyos.data_forge.catalog_fetch_binding.v1",
            version="1.0.0",
        ),
        expected_producer=fetch_producer,
        expected_inputs=(),
        expected_canon=artifacts.CanonInfo.from_spec(
            canon.CanonSpec(forbid_floats=False, exclude_none=False)
        ),
        require_selected_profile=True,
    )

    snapshot = DataSnapshotOwnerBound(
        data_ref=payload_ref,
        source_lineage=MeasurementRootDataSnapshotLineage(
            measurement_root_ref=evidence.measurement_root_ref,
            fetch_receipt_ref=fetch_receipt_ref,
            catalog_binding_ref=catalog_binding_ref,
        ),
        stats={
            "snapshot_id": str(payload_ref.artifact_id),
            "observed_row_count": evidence.payload.observed_row_count,
        },
        notes=[evidence.payload.limitation],
    )
    snapshot_ref = store.put_json(
        snapshot,
        artifacts.PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name="polisyos.core.DataSnapshot",
                version="0.3.0",
            ),
            inputs=[
                artifacts.input_ref_from_artifact_ref(payload_ref, role="fetched_payload"),
                artifacts.input_ref_from_artifact_ref(
                    evidence.measurement_root_ref, role="measurement_root"
                ),
                artifacts.input_ref_from_artifact_ref(fetch_receipt_ref, role="fabric_fetch"),
                artifacts.input_ref_from_artifact_ref(catalog_binding_ref, role="catalog_binding"),
            ],
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    if snapshot_ref.manifest_profile_sha256 is None:
        raise FabricMeasurementRootBindingError("measurement_root_snapshot_profile_unverified")
    return DataSnapshotRef.model_validate(snapshot_ref.model_dump(mode="python"))


def resolve_measurement_root_evidence(
    *,
    store: artifacts.ArtifactStore,
    measurement_root: ArtifactEnvelope,
    catalog: read_api.catalog.DatasetCatalogGraph,
    providers: RetrievalProviders | None = None,
    execution_scope_binding: MeasurementRootExecutionBinding | None = None,
    replay_source: bool = True,
) -> ResolvedMeasurementRootEvidence:
    """Resolve a supplied root and expose only its content-bound custody refs.

    ``MeasurementRoot`` is deliberately not a source/family/trust authority.
    The returned refs are suitable for lineage inputs after the existing
    Fabric fetch, payload, and Catalog owners have revalidated the chain. The
    ordinary N7 retained-input consumer sets ``replay_source=False`` after the
    producer has recorded source agreement; that candidate check establishes
    custody and current selection, not current external source agreement.
    """

    from polisyos.core.artifacts import load_core_json_artifact

    execution_scope_binding = _require_measurement_root_execution_binding(execution_scope_binding)
    if not isinstance(measurement_root, ArtifactEnvelope):
        raise FabricMeasurementRootBindingError("measurement_root_envelope_invalid")
    if (
        measurement_root.ref.artifact_type != "BaseDataset"
        or measurement_root.ref.schema_ref != FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION
        or not isinstance(measurement_root.payload_ref, str)
        or not measurement_root.payload_ref.startswith("sha256:")
    ):
        raise FabricMeasurementRootBindingError("measurement_root_envelope_invalid")
    try:
        if measurement_root.payload_manifest_profile_sha256 is None:
            raise FabricMeasurementRootBindingError("measurement_root_selected_profile_missing")
        store = _require_core_json_artifact_store(store)
        payload_artifact_id = artifacts.ArtifactID(measurement_root.payload_ref)
        measurement_root_payload_ref = artifacts.ArtifactRef(
            artifact_id=payload_artifact_id,
            kind="policyos.gy.measurement_root_payload",
            media_type="application/json",
            manifest_profile_sha256=measurement_root.payload_manifest_profile_sha256,
        )
        payload_manifest = store.get_manifest(measurement_root_payload_ref)
        payload = FabricMeasurementRootPayload.model_validate(
            load_core_json_artifact(store, measurement_root_payload_ref)
        )
        if (
            payload_manifest.kind != "policyos.gy.measurement_root_payload"
            or payload_manifest.media_type != "application/json"
            or measurement_root_payload_ref.artifact_id != payload_artifact_id
        ):
            raise FabricMeasurementRootBindingError("measurement_root_payload_manifest_invalid")
        resolved = resolve_fabric_measurement_root(
            store=store,
            source_artifact_id=measurement_root.payload_ref,
            catalog=catalog,
            providers=providers,
            manifest_profile_sha256=measurement_root.payload_manifest_profile_sha256,
            execution_scope_binding=execution_scope_binding,
            replay_source=replay_source,
        )
    except FabricMeasurementRootBindingError:
        raise
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        raise FabricMeasurementRootBindingError("measurement_root_custody_unresolved") from exc

    # The canonical producer emits a BaseDataset envelope whose
    # ``producer_roots`` carries the MeasurementRoot.  Compare the complete
    # canonical projection, including that root, before accepting custody.
    expected_envelope = _fabric_measurement_envelope(
        payload,
        measurement_root.payload_ref,
        payload_manifest_profile_sha256=measurement_root.payload_manifest_profile_sha256,
        execution_scope_binding=execution_scope_binding,
    )
    if expected_envelope.model_dump(mode="json") != measurement_root.model_dump(mode="json"):
        raise FabricMeasurementRootBindingError("measurement_root_envelope_projection_mismatch")
    if measurement_root.producer_roots != expected_envelope.producer_roots:
        raise FabricMeasurementRootBindingError("measurement_root_producer_root_mismatch")
    # Replay is the independent source-side check; it must emit the same
    # canonical BaseDataset and producer root as the supplied envelope.
    if resolved.model_dump(mode="json") != measurement_root.model_dump(mode="json"):
        raise FabricMeasurementRootBindingError("measurement_root_envelope_projection_mismatch")
    if measurement_root.ref.content_hash != expected_envelope.ref.content_hash:
        raise FabricMeasurementRootBindingError("measurement_root_content_hash_mismatch")
    expected_input_artifact = ArtifactRef(
        artifact_id=f"fabric-fetch-{payload.fetch_receipt_ref.artifact_id.hex}",
        artifact_type="FabricFetchReceipt",
        content_hash=str(payload.fetch_receipt_ref.artifact_id),
        schema_ref="polisyos.fabric.fetch_receipt.v1",
        uri=f"cas://{payload.fetch_receipt_ref.artifact_id}",
        version="v1",
    )
    if resolved.input_artifacts != [expected_input_artifact]:
        raise FabricMeasurementRootBindingError("measurement_root_fetch_ref_mismatch")
    return ResolvedMeasurementRootEvidence(
        envelope=resolved,
        payload=payload,
        measurement_root_ref=measurement_root_payload_ref,
        fetch_receipt_ref=payload.fetch_receipt_ref,
        catalog_binding_ref=payload.catalog_binding_ref,
        evidence_fingerprint=_measurement_root_evidence_fingerprint(
            envelope=resolved,
            payload=payload,
            measurement_root_ref=measurement_root_payload_ref,
            fetch_receipt_ref=payload.fetch_receipt_ref,
            catalog_binding_ref=payload.catalog_binding_ref,
        ),
    )


def _validate_compiled_fabric_measurement_binding(
    *,
    store: artifacts.ArtifactStore,
    evidence: ResolvedMeasurementRootEvidence,
    requirement: DataRequirementSpec,
    capability_resolutions: Sequence[CapabilityRequirementResolution] | None = None,
    catalog: read_api.catalog.DatasetCatalogGraph,
    providers: RetrievalProviders,
    execution_scope_binding: MeasurementRootExecutionBinding,
) -> tuple[str, ...]:
    """Join one compiled candidate requirement to the selected captured rows.

    The compiler-to-Catalog projection is only a query. This check rejoins the
    persisted receipt to its current Catalog source/profile and checks every
    returned row against roles declared by the selected connector contract. It
    establishes capture custody and candidate scope, not current source truth,
    model-port representation, grounding, or publication authority.
    """
    from polisyos.fabric import project_data_requirement_to_catalog_needs
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.fabric.retrieval.custody import read_captured_fetch
    from polisyos.ir import TimeFrequency

    if type(requirement) is not DataRequirementSpec:
        raise FabricMeasurementRootBindingError("measurement_requirement_not_established")
    _validate_resolved_measurement_root_evidence(
        evidence, store=store, execution_scope_binding=execution_scope_binding
    )
    projection_input = requirement.model_dump(mode="json")
    if capability_resolutions is not None:
        projection_input["capability_requirement_resolutions"] = [
            resolution.model_dump(mode="json") for resolution in capability_resolutions
        ]
    needs, projection = project_data_requirement_to_catalog_needs(
        compiled_requirement_spec=projection_input
    )
    if projection.get("disposition") != "candidate_only" or len(needs) != 1:
        raise FabricMeasurementRootBindingError("measurement_requirement_projection_unresolved")
    need = needs[0]
    if (
        not need.geography
        or not need.time_start
        or not need.time_end
        or need.granularity not in {"annual", TimeFrequency.YEAR.value}
    ):
        raise FabricMeasurementRootBindingError("measurement_requirement_scope_unresolved")
    if not isinstance(providers.registry, ConnectorRegistry):
        raise FabricMeasurementRootBindingError("measurement_requirement_contract_unresolved")
    captured = read_captured_fetch(
        store=store,
        fetch_receipt_ref=evidence.fetch_receipt_ref,
        catalog=catalog,
    )
    payload = evidence.payload
    receipt = captured.receipt
    binding = captured.catalog_binding
    plan = receipt.used_plan
    if (
        captured.fetch_receipt_ref != payload.fetch_receipt_ref
        or captured.payload_ref != payload.payload_ref
        or captured.catalog_binding_ref != payload.catalog_binding_ref
        or plan.metric_id != need.metric
        or binding.metric_id != need.metric
        or plan.dataset_id != binding.target.request_dataset_id
        or not _measurement_fetch_result_is_complete(
            receipt.result,
            expected_row_count=payload.observed_row_count,
        )
    ):
        raise FabricMeasurementRootBindingError("measurement_requirement_metric_mismatch")
    _validate_fabric_measurement_source_selection(
        catalog=catalog,
        catalog_binding=binding,
        connector_id=plan.connector_id,
        profile_id=plan.profile_id,
        providers=providers,
    )
    selected_distributions = tuple(
        item
        for item in catalog.get_distributions(binding.target.catalog_dataset_id)
        if item.id == binding.target.distribution_id
    )
    if (
        len(selected_distributions) != 1
        or not math.isfinite(selected_distributions[0].quality_score)
        or not 0.0 <= selected_distributions[0].quality_score <= 1.0
        or selected_distributions[0].quality_score < need.quality_min
    ):
        raise FabricMeasurementRootBindingError("measurement_requirement_quality_unresolved")
    contract, revision = providers.registry.resolve_schema_contract(
        connector_id=plan.connector_id,
        dataset_id=plan.dataset_id,
    )
    if contract is None:
        raise FabricMeasurementRootBindingError("measurement_requirement_contract_unresolved")
    validation = providers.registry.validate_fetch_result(
        connector_id=plan.connector_id,
        dataset_id=plan.dataset_id,
        result=captured.result,
    )
    if (
        validation.errors
        or validation.contract_id != contract.contract_id
        or validation.contract_version != str(contract.schema_version)
        or validation.contract_content_hash != contract.content_hash
    ):
        raise FabricMeasurementRootBindingError("measurement_requirement_contract_unresolved")

    legacy_wdi = (
        contract.connector_id == "worldbank.wdi"
        and contract.contract_id == "worldbank.wdi.generic"
        and contract.model_copy(update={"measurement_observation_roles": None}).content_hash
        == payload.connector_contract_content_hash
        and payload.connector_contract_id == contract.contract_id
        and payload.connector_contract_version == str(contract.schema_version)
    )
    if legacy_wdi:
        _validate_wdi_requirement_rows(
            captured.result.data,
            requirement=requirement,
            geography=need.geography,
            start=need.time_start,
            end=need.time_end,
            dataset_id=plan.dataset_id,
        )
        row_limitations = (
            "historical_wdi_role_map_not_established",
            "model_port_representation_binding_not_established",
            "model_port_unit_binding_not_established",
            "model_port_period_basis_binding_not_established",
        )
    else:
        if (
            contract.contract_id != payload.connector_contract_id
            or contract.content_hash != payload.connector_contract_content_hash
            or str(contract.schema_version) != payload.connector_contract_version
        ):
            raise FabricMeasurementRootBindingError("measurement_requirement_contract_unresolved")
        row_limitations = _validate_fabric_measurement_observation_rows(
            captured.result.data,
            contract=contract,
            requirement=requirement,
            need=need,
            request_dataset_id=plan.dataset_id,
        )
    current_contract, current_revision = providers.registry.resolve_schema_contract(
        connector_id=plan.connector_id,
        dataset_id=plan.dataset_id,
    )
    if current_revision != revision or current_contract != contract:
        raise FabricMeasurementRootBindingError("measurement_requirement_contract_changed")
    if catalog.verify_fetch_binding(binding) != binding:
        raise FabricMeasurementRootBindingError("measurement_requirement_catalog_changed")
    limitations = projection.get("limitations")
    if not isinstance(limitations, list) or any(not isinstance(item, str) for item in limitations):
        raise FabricMeasurementRootBindingError("measurement_requirement_projection_unresolved")
    legacy_limitations = ("worldbank_indicator_id_may_be_request_fallback",) if legacy_wdi else ()
    return (
        *limitations,
        *row_limitations,
        *legacy_limitations,
        "catalog_quality_score_is_source_asserted",
        "source_agreement_not_replayed_at_candidate_consumption",
        "candidate_measurement_authority_not_established",
    )


def _validate_wdi_requirement_rows(
    data: object,
    *,
    requirement: DataRequirementSpec,
    geography: str,
    start: str,
    end: str,
    dataset_id: str,
) -> None:
    """Check actual normalized WDI rows, including an annual coverage denominator."""
    import pandas as pd
    import pyarrow as pa

    if isinstance(data, pd.DataFrame):
        rows = data.to_dict(orient="records")
    elif isinstance(data, pa.Table):
        rows = data.to_pylist()
    elif isinstance(data, (list, tuple)):
        rows = list(data)
    else:
        raise FabricMeasurementRootBindingError("measurement_requirement_rows_unresolved")
    country = read_api.catalog.normalize_country_code(geography)

    def boundary_for(value: str, *, start_boundary: bool) -> date:
        try:
            if len(value) == 4 and value.isdigit():
                return date(int(value), 1, 1) if start_boundary else date(int(value), 12, 31)
            return date.fromisoformat(value)
        except (TypeError, ValueError) as exc:
            raise FabricMeasurementRootBindingError(
                "measurement_requirement_time_unresolved"
            ) from exc

    start_date = boundary_for(start, start_boundary=True)
    end_date = boundary_for(end, start_boundary=False)
    if start_date > end_date:
        raise FabricMeasurementRootBindingError("measurement_requirement_time_order_invalid")
    if (start_date.month, start_date.day) != (1, 1) or (end_date.month, end_date.day) != (12, 31):
        raise FabricMeasurementRootBindingError(
            "measurement_requirement_partial_year_not_established"
        )
    first, last = start_date.year, end_date.year
    if not country or not rows or any(not isinstance(row, Mapping) for row in rows):
        raise FabricMeasurementRootBindingError("measurement_requirement_scope_unresolved")
    values_by_year: dict[int, bool] = {}
    for row in rows:
        value_year = row.get("year")
        if isinstance(value_year, bool):
            raise FabricMeasurementRootBindingError("measurement_requirement_scope_mismatch")
        try:
            year = int(str(value_year))
        except (TypeError, ValueError) as exc:
            raise FabricMeasurementRootBindingError(
                "measurement_requirement_scope_mismatch"
            ) from exc
        if (
            row.get("indicator_id") != dataset_id
            or read_api.catalog.normalize_country_code(row.get("country_code")) != country
            or not first <= year <= last
            or year in values_by_year
        ):
            raise FabricMeasurementRootBindingError("measurement_requirement_scope_mismatch")
        value = row.get("value")
        try:
            valid_value = not isinstance(value, bool) and math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            valid_value = False
        values_by_year[year] = valid_value
    required_years = last - first + 1
    present = sum(values_by_year.values())
    completeness = present / required_years
    if (
        completeness < requirement.quality_minima.min_completeness
        or 1.0 - completeness > requirement.missingness_tolerance
    ):
        raise FabricMeasurementRootBindingError("measurement_requirement_coverage_incomplete")


def admit_measurement_root_to_substrate_registry(
    *,
    store: artifacts.ArtifactStore,
    measurement_root: ArtifactEnvelope,
    catalog: read_api.catalog.DatasetCatalogGraph,
    baseline_registry: SubstrateRegistry,
    registration: SubstrateRegistration,
    l5_authority: L5CatalogAuthority,
    baseline_registry_ref: artifacts.ArtifactRef | None = None,
    providers: RetrievalProviders | None = None,
    execution_scope_binding: MeasurementRootExecutionBinding | None = None,
) -> MeasurementRootRegistryAdmission:
    """Replay a root, then admit one independent owner registration.

    This function stops at registry persistence.  It does not construct a
    world-model record, cycle context, growth receipt, H1, or N5 input.
    """

    evidence = resolve_measurement_root_evidence(
        store=store,
        measurement_root=measurement_root,
        catalog=catalog,
        providers=providers,
        execution_scope_binding=execution_scope_binding,
    )
    from polisyos.runtime.quality.substrate_registry import (
        persist_measurement_root_substrate_registry,
    )

    return persist_measurement_root_substrate_registry(
        store,
        baseline_registry=baseline_registry,
        registration=registration,
        l5_authority=l5_authority,
        evidence=evidence,
        baseline_registry_ref=baseline_registry_ref,
        execution_scope_binding=execution_scope_binding,
    )


def produce_phase2_recorded_panel_measurement_root(
    *,
    store: artifacts.FileSystemCAS,
) -> artifacts.ArtifactRef:
    """Persist the canonical measured panel with its assumption boundary."""
    return produce_recorded_panel_method_input(
        store=store,
        method_fqn="causal.inference.synthetic_control@2.0.0",
    ).observational_data_ref


def _recorded_panel_bundle_dir() -> Path:
    return (
        Path(__file__).resolve().parents[4]
        / "production_data"
        / "ukraine_agent_simulation_baseline_20260410"
        / "production_bundle"
        / "bundles"
        / "calibration_bundle_v1"
    )


def _recorded_file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _recorded_json_sha256(payload: object) -> str:
    return hashlib.sha256(
        canon.to_canonical_bytes(
            payload,
            spec=canon.CanonSpec(forbid_floats=False),
        )
    ).hexdigest()


def _validated_recorded_source(
    source: RecordedPanelSource | None,
) -> tuple[RecordedPanelSource, str, int, str]:
    bundle_dir = _recorded_panel_bundle_dir().resolve()
    source = RecordedPanelSource.model_validate(
        (
            source
            or RecordedPanelSource(
                parquet_path=bundle_dir / "observation_panel_monthly.parquet",
                manifest_path=bundle_dir / "calibration_bundle_manifest.json",
            )
        ).model_dump(mode="python")
    )
    parquet_path = source.parquet_path.resolve()
    manifest_path = source.manifest_path.resolve()
    if (
        parquet_path.parent != bundle_dir
        or parquet_path.name != "observation_panel_monthly.parquet"
        or manifest_path != bundle_dir / "calibration_bundle_manifest.json"
    ):
        raise MeasurementRootBindingError("unrecognized_recorded_source_owner")
    try:
        manifest_bytes = manifest_path.read_bytes()
        manifest = read_api.ukraine.CalibrationBundleManifest.model_validate_json(manifest_bytes)
        record = manifest.outputs.get(parquet_path.name)
        if (
            manifest.artifact_name != manifest_path.name
            or record is None
            or Path(record.path).name != parquet_path.name
            or any(
                finding.severity.lower() in {"error", "fatal"} for finding in manifest.validation
            )
        ):
            raise MeasurementRootBindingError("recorded_source_manifest_invalid")
        source_hash = _recorded_file_sha256(parquet_path)
        size = parquet_path.stat().st_size
        if record.sha256 != source_hash or record.size_bytes != size:
            raise MeasurementRootBindingError("recorded_source_hash_mismatch")
    except (OSError, ValueError) as exc:
        raise MeasurementRootBindingError("recorded_source_unreadable") from exc
    return (
        RecordedPanelSource(parquet_path=parquet_path, manifest_path=manifest_path),
        source_hash,
        size,
        hashlib.sha256(manifest_bytes).hexdigest(),
    )


def _sum_recorded_values(values: Sequence[float]) -> float:
    """Sum unchanged finite binary64 values exactly, then round once to six digits."""
    if not values or any(not math.isfinite(value) for value in values):
        raise MeasurementRootBindingError("recorded_values_nonfinite_or_empty")
    ratios = [value.as_integer_ratio() for value in values]
    denominator = max(divisor for _, divisor in ratios)
    numerator = sum(value * (denominator // divisor) for value, divisor in ratios)
    try:
        rounded = float(round(Fraction(numerator, denominator), 6))
    except OverflowError as exc:
        raise MeasurementRootBindingError("recorded_aggregate_not_finite") from exc
    if not math.isfinite(rounded):
        raise MeasurementRootBindingError("recorded_aggregate_not_finite")
    return rounded


@lru_cache(maxsize=16)
def _extract_recorded_panel_rows(
    parquet_path: str,
    source_sha256: str,
    manifest_sha256: str,
    recipe_json: str,
) -> tuple[tuple[str, str, float], ...]:
    import duckdb

    recipe = RecordedPanelRecipe.model_validate_json(recipe_json)
    query = """
        WITH filtered AS (
            SELECT
                CAST(entity_id AS VARCHAR) AS entity_id,
                CAST(period_start AS DATE) AS period_start,
                LIST(CAST(observed_value AS DOUBLE)) AS observed_value
            FROM read_parquet(?)
            WHERE family = ?
              AND metric_id = ?
              AND observed_value IS NOT NULL
              AND CAST(entity_id AS VARCHAR) IN (SELECT UNNEST(?))
              AND CAST(period_start AS DATE) >= CAST(? AS DATE)
              AND CAST(period_start AS DATE) <= CAST(? AS DATE)
            GROUP BY 1, 2
        ),
        complete_periods AS (
            SELECT period_start
            FROM filtered
            GROUP BY period_start
            HAVING COUNT(*) = ?
            ORDER BY period_start
            LIMIT ?
        )
        SELECT entity_id, CAST(period_start AS VARCHAR) AS period_start, observed_value
        FROM filtered
        JOIN complete_periods USING (period_start)
        ORDER BY period_start, entity_id
    """
    with duckdb.connect(database=":memory:") as connection:
        rows = connection.execute(
            query,
            [
                parquet_path,
                recipe.family,
                recipe.metric_id,
                list(recipe.entity_ids),
                str(recipe.period_start),
                str(recipe.period_end),
                len(recipe.entity_ids),
                recipe.period_count,
            ],
        ).fetchall()
    if _recorded_file_sha256(Path(parquet_path)) != source_sha256:
        raise MeasurementRootBindingError("recorded_source_hash_mismatch_during_extraction")
    if len(rows) != len(recipe.entity_ids) * recipe.period_count:
        raise MeasurementRootBindingError(
            "incomplete_recorded_panel: expected "
            f"{len(recipe.entity_ids) * recipe.period_count} rows, got {len(rows)}"
        )
    return tuple(
        (str(entity), str(period), _sum_recorded_values(values)) for entity, period, values in rows
    )


def _recorded_panel_payload(
    source: RecordedPanelSource | None,
    recipe: RecordedPanelRecipe,
) -> tuple[dict[str, Any], dict[str, Any]]:
    source, source_hash, size, manifest_hash = _validated_recorded_source(source)
    rows = _extract_recorded_panel_rows(
        str(source.parquet_path),
        source_hash,
        manifest_hash,
        recipe.model_dump_json(),
    )
    period_order = sorted({str(row[1]) for row in rows})
    values = {(entity, period): value for entity, period, value in rows}
    provenance = {
        "source": source,
        "source_sha256": source_hash,
        "source_size_bytes": size,
        "manifest_sha256": manifest_hash,
        "recipe": recipe,
        "selected_rows_sha256": _recorded_json_sha256(rows),
        "selected_row_count": len(rows),
    }
    payload = {
        "outcome": [
            [values[(entity_id, period)] for period in period_order]
            for entity_id in recipe.entity_ids
        ],
        "treatment": list(recipe.treatment),
        "time_treatment": recipe.time_treatment,
        "unit_ids": list(recipe.entity_ids),
        "time_index": period_order,
        "metadata": {
            "input_provenance": "measurement_rooted",
            "source": "recorded_rows",
            "source_path": str(source.parquet_path),
            "source_manifest": str(source.manifest_path),
            "source_sha256": source_hash,
            "manifest_sha256": manifest_hash,
            "recipe": recipe.model_dump(mode="json"),
            "selected_rows_sha256": provenance["selected_rows_sha256"],
            "row_count": len(rows),
            "measured_fields": ["outcome", "unit_ids", "time_index"],
            "assumed_fields": ["treatment", "time_treatment"],
            "decision_grade": "descriptive_only",
            "causal_identification_established": False,
        },
    }
    return payload, provenance


def _materialize_recorded_method_input(
    method_fqn: str,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    from polisyos.foundry.data_plane import materialize_method_contract
    from polisyos.foundry.methods import MethodRegistry, ensure_all_methods_registered
    from polisyos.foundry.methods.selection import method_accepts_input_contract

    try:
        registry = MethodRegistry.get_instance()
        if registry.get_signature(method_fqn) is None:
            ensure_all_methods_registered()
        method = registry.get(method_fqn)
        signature = registry.get_signature(method_fqn)
        if signature is None or not method_accepts_input_contract(
            method,
            _RECORDED_PANEL_TARGET["contract_id"],
        ):
            raise MeasurementRootBindingError("recorded_input_method_contract_incompatible")
        typed = materialize_method_contract(
            contract_target=_RECORDED_PANEL_TARGET,
            contract_payload=payload,
        )
        return typed.model_dump(mode="json"), signature.stable_digest()
    except (ValueError, KeyError, TypeError) as exc:
        raise MeasurementRootBindingError("recorded_input_method_contract_invalid") from exc


def _put_recorded_artifact(
    store: artifacts.FileSystemCAS,
    payload: object,
    *,
    kind: str,
    schema: str,
    inputs: Sequence[artifacts.InputRef] = (),
) -> artifacts.ArtifactRef:
    return store.put_json(
        payload,
        artifacts.PutOptions(
            kind=kind,
            media_type="application/json",
            inputs=list(inputs),
            schema=artifacts.SchemaInfo(name=schema, version=schema.rsplit(".v", 1)[-1] + ".0"),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.data_forge_binding.produce_recorded_panel_method_input",
                version="phase2.v3",
            ),
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
    )


def recorded_panel_method_input_target() -> ContractCompatibilityTarget:
    """Return the exact contract target owned by the recorded-panel producer."""
    return ContractCompatibilityTarget.model_validate(dict(_RECORDED_PANEL_TARGET))


def produce_recorded_panel_method_input(
    *,
    store: artifacts.FileSystemCAS,
    method_fqn: str,
    source: RecordedPanelSource | None = None,
    recipe: RecordedPanelRecipe | None = None,
) -> RecordedPanelMethodInput:
    """Bind recorded rows to an accepted method DTO and persist recomputation custody.

    The canonical calibration owner supplies outcome observations. Treatment and
    intervention time remain declared assumptions, so this grants no causal
    identification, calibration or publication authority.
    """
    recipe = RecordedPanelRecipe.model_validate((recipe or RecordedPanelRecipe()).model_dump())
    payload, provenance = _recorded_panel_payload(source, recipe)
    payload, signature_digest = _materialize_recorded_method_input(method_fqn, payload)
    envelope = ObservationMethodInputEnvelope(
        contract_target=_RECORDED_PANEL_TARGET,
        contract_payload=payload,
    )
    data_ref = _put_recorded_artifact(
        store,
        envelope.model_dump(mode="json"),
        kind=OBSERVATION_METHOD_INPUT_KIND,
        schema=WORKSPACE_RECORDED_PANEL_SCHEMA_VERSION,
    )
    receipt = RecordedPanelBindingReceipt(
        **provenance,
        method_fqn=method_fqn,
        method_signature_digest=signature_digest,
        contract_target=dict(_RECORDED_PANEL_TARGET),
        observational_data_ref=data_ref,
    )
    receipt_ref = _put_recorded_artifact(
        store,
        receipt.model_dump(mode="json"),
        kind="runtime.recorded_panel_method_binding",
        schema=RECORDED_PANEL_BINDING_SCHEMA_VERSION,
        inputs=[artifacts.InputRef(artifact_id=data_ref.artifact_id, role="observational_data")],
    )
    return RecordedPanelMethodInput(
        contract_target=dict(_RECORDED_PANEL_TARGET),
        contract_payload=payload,
        observational_data_ref=data_ref,
        binding_receipt_ref=receipt_ref,
        receipt=receipt,
    )


def verify_recorded_panel_method_input(
    *,
    store: artifacts.ArtifactStore,
    binding_receipt_ref: artifacts.ArtifactRef,
) -> RecordedPanelMethodInput:
    """Resolve and rederive the complete panel before granting measured-input custody."""
    from polisyos.core.artifacts import (
        load_core_json_artifact,
        validate_core_model_json_artifact,
    )

    try:
        binding_receipt_ref = artifacts.ArtifactRef.model_validate(
            binding_receipt_ref.model_dump(mode="python")
        )
        if (
            binding_receipt_ref.kind != "runtime.recorded_panel_method_binding"
            or binding_receipt_ref.media_type != "application/json"
        ):
            raise MeasurementRootBindingError("recorded_artifact_identity_mismatch")
        store = _require_core_json_artifact_store(store)
        binding_manifest = store.get_manifest(binding_receipt_ref)
        if (
            binding_manifest.kind != binding_receipt_ref.kind
            or binding_manifest.media_type != binding_receipt_ref.media_type
            or binding_manifest.artifact_schema
            != artifacts.SchemaInfo(
                name=RECORDED_PANEL_BINDING_SCHEMA_VERSION,
                version="2.0",
            )
        ):
            raise MeasurementRootBindingError("recorded_artifact_identity_mismatch")
        receipt = validate_core_model_json_artifact(
            RecordedPanelBindingReceipt, store, binding_receipt_ref
        )
        if binding_manifest.inputs != [
            artifacts.InputRef(
                artifact_id=receipt.observational_data_ref.artifact_id,
                role="observational_data",
            )
        ]:
            raise MeasurementRootBindingError("recorded_artifact_identity_mismatch")
        payload, provenance = _recorded_panel_payload(receipt.source, receipt.recipe)
        if provenance["manifest_sha256"] != receipt.manifest_sha256:
            raise MeasurementRootBindingError("recorded_manifest_hash_mismatch")
        if provenance["source_sha256"] != receipt.source_sha256:
            raise MeasurementRootBindingError("recorded_source_hash_mismatch")
        payload, signature_digest = _materialize_recorded_method_input(receipt.method_fqn, payload)
        data_manifest = store.get_manifest(receipt.observational_data_ref)
        if (
            receipt.observational_data_ref.kind != OBSERVATION_METHOD_INPUT_KIND
            or receipt.observational_data_ref.media_type != "application/json"
            or data_manifest.kind != receipt.observational_data_ref.kind
            or data_manifest.media_type != receipt.observational_data_ref.media_type
            or data_manifest.artifact_schema
            != artifacts.SchemaInfo(
                name=WORKSPACE_RECORDED_PANEL_SCHEMA_VERSION,
                version="3.0",
            )
        ):
            raise MeasurementRootBindingError("recorded_artifact_identity_mismatch")
        actual_payload = load_core_json_artifact(store, receipt.observational_data_ref)
        expected_payload = ObservationMethodInputEnvelope(
            contract_target=_RECORDED_PANEL_TARGET,
            contract_payload=payload,
        ).model_dump(mode="json")
        if actual_payload != expected_payload:
            raise MeasurementRootBindingError("recorded_extraction_mismatch")
        expected = RecordedPanelBindingReceipt(
            **provenance,
            method_fqn=receipt.method_fqn,
            method_signature_digest=signature_digest,
            contract_target=dict(_RECORDED_PANEL_TARGET),
            observational_data_ref=receipt.observational_data_ref,
        )
        if receipt != expected:
            raise MeasurementRootBindingError("recorded_binding_receipt_mismatch")
        return RecordedPanelMethodInput(
            contract_target=dict(_RECORDED_PANEL_TARGET),
            contract_payload=payload,
            observational_data_ref=receipt.observational_data_ref,
            binding_receipt_ref=binding_receipt_ref,
            receipt=receipt,
        )
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise MeasurementRootBindingError("recorded_binding_unreadable") from exc


def build_default_workspace_catalog_graph() -> CatalogGraphProtocol:
    """Build the canonical workspace fixture DatasetCatalogGraph."""

    return read_api.catalog.build_slice0_fixture_catalog_graph()


def source_requirement_for_catalog_binding(
    *,
    manifest: _SourceRequirementScopeProtocol,
    selected: _CatalogRecordProtocol,
    distributions: list[dict[str, Any]],
    connector_type: str,
) -> tuple[DataRequirementSpec, dict[str, Any]]:
    """Build the DataRequirementSpec/source-contract payload for a catalog root."""

    selected_payload = selected.model_dump(mode="json")
    source_registry_entry = _catalog_source_registry_entry(selected)
    source_registry_payload = (
        source_registry_entry.model_dump(mode="json") if source_registry_entry is not None else {}
    )
    facet_values = _source_contract_facet_values(
        manifest=manifest,
        selected_payload=selected_payload,
        distributions=distributions,
        connector_type=connector_type,
        source_registry_payload=source_registry_payload,
    )
    freshness = facet_values["freshness"]
    if not isinstance(freshness, str) or not freshness or freshness != freshness.strip():
        raise FabricMeasurementRootBindingError("measurement_root_source_freshness_not_established")
    source_contract_requirement = {
        "requirement_id": f"req-{_gy_slug(manifest.fixture_id)}",
        "claim_id": f"claim-{_gy_slug(manifest.fixture_id)}",
        "dataset_id": selected.id,
        "connector_type": connector_type,
        "mandatory_facets": sorted(WORKSPACE_SOURCE_CONTRACT_FACETS),
        "facet_refs": {},
        "facet_values": facet_values,
        "source_registry_entry": source_registry_payload,
        "rule_version": "policyos.gy.source_contract_16_facets.v1",
    }
    spec = DataRequirementSpec(
        requirement_id=source_contract_requirement["requirement_id"],
        claim_id=source_contract_requirement["claim_id"],
        claim_family="measurement_root",
        claim_type="source_quality",
        claim_use="estimate_port",
        required_data_families=(str(selected_payload.get("source") or connector_type),),
        scope=DataRequirementScope(
            population=manifest.population,
            geography=manifest.jurisdiction,
            jurisdiction=manifest.jurisdiction,
            time=manifest.time_horizon,
            time_role="observation_time",
        ),
        recency_horizon=freshness,
        lineage_strictness="strict",
        quality_minima=DataQualityMinimums(
            min_quality_score=0.7,
            min_completeness=0.9,
            required_quality_refs=("source_contract.quality_floor",),
        ),
        missingness_tolerance=0.05,
        transformation_tolerance="traceable",
        admissibility_predicates=(
            "connector_execution_ready",
            "source_contract_16_facets_present",
            "measurement_root_fetchable",
        ),
        mandatory_facets=tuple(sorted(WORKSPACE_SOURCE_CONTRACT_FACETS)),
        facet_refs=(),
        concept_spine_refs=(f"concept://gy/{_gy_slug(manifest.construct_scope_query)}",),
        authority_profile_refs=("authority_profile://gy/measurement_root_descriptive",),
        rule_version_ref="policyos.gy.data_requirement_admission.v1",
        producer="polisyos.runtime.quality.data_forge_binding.MeasurementRootProducer",
        source_requirement_refs=(f"catalog:{selected.id}",),
        metadata={"gy_source_contract": source_contract_requirement},
    )
    return spec, source_contract_requirement


def measurement_rows_for_catalog_payload(
    selected_payload: Mapping[str, object],
) -> list[dict[str, Any]]:
    """Return recorded source rows for a catalog payload when the workspace has a cassette."""

    source_dataset_id = str(selected_payload.get("source_dataset_id") or "").strip()
    dataset_id = str(selected_payload.get("dataset_id") or "").strip()
    rows = _RECORDED_WORLD_BANK_MEASUREMENT_ROWS.get(source_dataset_id) or (
        _RECORDED_WORLD_BANK_MEASUREMENT_ROWS.get(dataset_id) or ()
    )
    return [dict(row) for row in rows]


def canonical_catalog_result_for_workspace_loop(
    selected_payload: Mapping[str, object],
) -> dict[str, object]:
    """Return the stable catalog evidence fields used by workspace proof payloads."""

    payload = dict(selected_payload)
    payload.pop("similarity", None)
    payload.pop("search_explanation", None)
    return payload


def _catalog_source_registry_entry(selected: _CatalogRecordProtocol) -> object | None:
    try:
        registry = read_api.catalog.load_catalog_source_registry()
    except AttributeError, ImportError:
        return None
    source_id = str(getattr(selected, "source", "") or "").strip()
    if source_id:
        entry = registry.source_by_id(source_id)
        if entry is not None:
            return entry
    connector_type = str(getattr(selected, "connector_type", "") or "").strip()
    for entry in registry.sources:
        if entry.connector_id == connector_type:
            return entry
    return None


def _source_contract_facet_values(
    *,
    manifest: _SourceRequirementScopeProtocol,
    selected_payload: dict[str, object],
    distributions: list[dict[str, Any]],
    connector_type: str,
    source_registry_payload: dict[str, Any],
) -> dict[str, Any]:
    distribution = distributions[0] if distributions else {}
    access = (
        selected_payload.get("access") if isinstance(selected_payload.get("access"), dict) else {}
    )
    coverage = (
        selected_payload.get("coverage")
        if isinstance(selected_payload.get("coverage"), dict)
        else {}
    )
    quality = (
        selected_payload.get("quality") if isinstance(selected_payload.get("quality"), dict) else {}
    )
    source_registry_ref = source_registry_payload.get("source_id")
    selected_update_frequency = selected_payload.get("update_frequency", "")
    if selected_update_frequency is None or not isinstance(selected_update_frequency, str):
        raise FabricMeasurementRootBindingError("measurement_root_source_freshness_not_established")
    if selected_update_frequency:
        freshness = selected_update_frequency
    else:
        registry_update_frequency = source_registry_payload.get("update_frequency", "")
        if registry_update_frequency is None or not isinstance(registry_update_frequency, str):
            raise FabricMeasurementRootBindingError(
                "measurement_root_source_freshness_not_established"
            )
        freshness = registry_update_frequency
    validation_status = (
        "source_registry_verified"
        if selected_payload.get("id")
        and selected_payload.get("source_dataset_id")
        and selected_payload.get("variables")
        and connector_type
        and source_registry_ref
        and distribution.get("quality_score") is not None
        else "incomplete"
    )
    return {
        "authority_profile": "authority_profile://gy/measurement_root_descriptive",
        "connector": connector_type,
        "construct": manifest.construct_scope_query,
        "coverage": {
            "jurisdiction": manifest.jurisdiction,
            "population": manifest.population,
            "catalog_coverage": coverage,
        },
        "freshness": freshness,
        "granularity": coverage.get("granularity"),
        "jurisdiction": manifest.jurisdiction,
        "license": access.get("license") or selected_payload.get("license"),
        "lineage": {
            "catalog_dataset_id": selected_payload.get("id"),
            "source_dataset_id": selected_payload.get("source_dataset_id"),
            "source_registry_ref": source_registry_ref,
        },
        "population": manifest.population,
        "quality_floor": {
            "min_quality_score": 0.7,
            "catalog_quality": quality,
            "distribution_quality_score": distribution.get("quality_score"),
        },
        "rule_version": "policyos.gy.source_contract_16_facets.v1",
        "scope": {
            "query": manifest.construct_scope_query,
            "time_horizon": manifest.time_horizon,
        },
        "source_class": selected_payload.get("source") or source_registry_payload.get("family"),
        "source_contract": {
            "candidate_ref": f"source-contract://gy/{manifest.fixture_id}",
            "validation_status": validation_status,
            "validated_from": (
                "catalog_source_registry+dataset_catalog_graph+distribution_quality"
            ),
        },
        "time_horizon": manifest.time_horizon,
        "variables": list(selected_payload.get("variables") or []),
    }


def _model_dump_or_none(value: object) -> object | None:
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


def _gy_slug(value: str) -> str:
    normalized = "".join(char.lower() if char.isalnum() else "-" for char in value)
    compact = "-".join(part for part in normalized.split("-") if part)
    return compact or "item"


@dataclass(frozen=True)
class DataForgeSnapshotBindingIssue:
    """One deterministic Data Forge snapshot-binding validation issue."""

    code: str
    role: str
    field: str
    message: str
    value: object | None = None
    next_action: str = (
        "Emit Data Forge snapshot binding evidence with snapshot id, CAS manifest "
        "identity, artifact ids, quality-gate refs, freshness, and read_api surface."
    )

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "code": self.code,
            "severity": "fail",
            "status": "fail",
            "role": self.role,
            "field": self.field,
            "message": self.message,
            "next_action": self.next_action,
            "phase": DATA_FORGE_SNAPSHOT_BINDING_PHASE,
        }
        if self.value is not None:
            payload["value"] = self.value
        return payload


def normalize_data_forge_snapshot_binding_report(
    report: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Normalize and validate runtime-owned Data Forge snapshot bindings."""

    observed_at = _utc(now)
    if not isinstance(report, Mapping):
        issue = DataForgeSnapshotBindingIssue(
            code="data_forge_snapshot_binding_missing",
            role="report",
            field=DATA_FORGE_SNAPSHOT_BINDING_REPORT_KEY,
            message=(
                "Serious runtime evidence is missing Data Forge snapshot/read-API binding evidence."
            ),
        )
        return _report_payload(
            source={},
            bindings=[],
            issues=[issue],
            now=observed_at,
        )

    source = {str(key): _json_value(value) for key, value in report.items()}
    issues: list[DataForgeSnapshotBindingIssue] = []
    if source.get("schema_version") != DATA_FORGE_SNAPSHOT_BINDING_SCHEMA_VERSION:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_binding_schema_version_invalid",
                role="report",
                field="schema_version",
                message="Data Forge snapshot binding report schema version is invalid.",
                value=source.get("schema_version"),
            )
        )

    blockers, blocker_issues = _runtime_blockers(source)
    issues.extend(blocker_issues)
    source_status = _clean_text(source.get("status") or source.get("quality_status"))
    if source_status is not None and source_status.casefold() == "blocked":
        if not blockers and not blocker_issues:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_runtime_blocker_missing",
                    role="report",
                    field="blockers",
                    message=(
                        "Blocked Data Forge snapshot binding report must preserve a "
                        "typed runtime blocker."
                    ),
                )
            )
        return _report_payload(
            source=source,
            bindings=[],
            issues=issues,
            now=observed_at,
            blockers=blockers,
            status_override="blocked",
        )

    raw_bindings = _binding_rows(source)
    bindings: list[dict[str, Any]] = []
    roles_seen: set[str] = set()
    for index, raw_binding in enumerate(raw_bindings, start=1):
        binding = {str(key): _json_value(value) for key, value in raw_binding.items()}
        role = _clean_text(binding.get("role")) or f"bindings[{index}]"
        if role in roles_seen:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_role_duplicate",
                    role=role,
                    field="role",
                    message=f"Data Forge snapshot role {role!r} appears more than once.",
                    value=role,
                )
            )
        roles_seen.add(role)
        _normalize_binding_surface(binding)
        _normalize_binding_report_defaults(binding, source)
        bindings.append(binding)
        issues.extend(_binding_issues(binding=binding, role=role, now=observed_at))

    for role in REQUIRED_DATA_FORGE_SNAPSHOT_ROLES:
        if role not in roles_seen:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_role_missing",
                    role=role,
                    field="bindings",
                    message=f"Data Forge snapshot binding for role {role!r} is missing.",
                )
            )

    return _report_payload(
        source=source,
        bindings=bindings,
        issues=issues,
        now=observed_at,
    )


def data_forge_snapshot_binding_scorecard_gates(
    report: Mapping[str, Any] | None,
    *,
    canary_kind: str,
    serious: bool,
) -> list[dict[str, Any]]:
    """Build scorecard gates for Data Forge snapshot/read-API binding evidence."""

    if not serious and not isinstance(report, Mapping):
        return []
    normalized = normalize_data_forge_snapshot_binding_report(report)
    if normalized.get("status") == "blocked":
        blockers = [
            dict(blocker)
            for blocker in normalized.get("blockers", [])
            if isinstance(blocker, Mapping)
        ]
        if blockers:
            status = "fail" if serious else "warn"
            return [
                {
                    "name": DATA_FORGE_SNAPSHOT_BINDING_GATE,
                    "stage": "materialization",
                    "code": str(blocker.get("code") or "data_forge_snapshot_binding_blocked"),
                    "status": status,
                    "layer": DATA_FORGE_SNAPSHOT_BINDING_LAYER,
                    "phase": DATA_FORGE_SNAPSHOT_BINDING_PHASE,
                    "message": str(
                        blocker.get("message")
                        or "Data Forge snapshot binding emitted a runtime blocker."
                    ),
                    "evidence_ref": str(
                        blocker.get("evidence_ref")
                        or f"quality_evidence/{DATA_FORGE_SNAPSHOT_BINDING_FILE}"
                    ),
                    "next_action": str(
                        blocker.get("next_action")
                        or (
                            "Resolve the Data Forge runtime blocker or explicitly "
                            "degrade the serious policy closeout."
                        )
                    ),
                    "blocking": serious,
                }
                for blocker in blockers
            ]
    issues = [dict(issue) for issue in normalized.get("issues", []) if isinstance(issue, Mapping)]
    if not issues:
        return [
            {
                "name": DATA_FORGE_SNAPSHOT_BINDING_GATE,
                "stage": "materialization",
                "code": DATA_FORGE_SNAPSHOT_BINDING_GATE,
                "status": "pass",
                "layer": DATA_FORGE_SNAPSHOT_BINDING_LAYER,
                "phase": DATA_FORGE_SNAPSHOT_BINDING_PHASE,
                "message": (
                    "Data Forge legal, catalog, academic, and domain snapshots are "
                    "bound to manifests, artifact ids, quality gates, and read APIs."
                ),
                "evidence_ref": (
                    f"quality_evidence/{DATA_FORGE_SNAPSHOT_BINDING_FILE}"
                    if isinstance(report, Mapping)
                    else None
                ),
                "next_action": None,
                "blocking": False,
            }
        ]
    status = "fail" if serious else "warn"
    return [
        {
            "name": DATA_FORGE_SNAPSHOT_BINDING_GATE,
            "stage": "materialization",
            "code": str(issue.get("code") or DATA_FORGE_SNAPSHOT_BINDING_GATE),
            "status": status,
            "layer": DATA_FORGE_SNAPSHOT_BINDING_LAYER,
            "phase": str(issue.get("phase") or DATA_FORGE_SNAPSHOT_BINDING_PHASE),
            "message": str(issue.get("message") or "Data Forge snapshot binding failed."),
            "evidence_ref": (
                f"quality_evidence/{DATA_FORGE_SNAPSHOT_BINDING_FILE}"
                if isinstance(report, Mapping)
                else None
            ),
            "next_action": str(issue.get("next_action") or ""),
            "blocking": serious,
            "missing_input": str(issue.get("field") or "") or None,
        }
        for issue in issues
    ]


def _report_payload(
    *,
    source: Mapping[str, Any],
    bindings: Sequence[Mapping[str, Any]],
    issues: Sequence[DataForgeSnapshotBindingIssue],
    now: datetime,
    blockers: Sequence[Mapping[str, Any]] = (),
    status_override: str | None = None,
) -> dict[str, Any]:
    payload = dict(source)
    payload["schema_version"] = DATA_FORGE_SNAPSHOT_BINDING_SCHEMA_VERSION
    payload["status"] = "fail" if issues else status_override or "pass"
    payload["capability_reality_status"] = "implemented"
    payload["runtime_authority_envelope"] = _authority_envelope()
    payload["observed_at"] = now.isoformat()
    payload["bindings"] = [dict(binding) for binding in bindings]
    if blockers:
        payload["blockers"] = [dict(blocker) for blocker in blockers]
    payload["summary"] = {
        "required_role_count": len(REQUIRED_DATA_FORGE_SNAPSHOT_ROLES),
        "bound_role_count": len(
            {str(binding.get("role")) for binding in bindings if _clean_text(binding.get("role"))}
        ),
        "claim_requirement_binding_count": sum(
            len(_claim_requirement_rows(binding)) for binding in bindings
        ),
        "issue_count": len(issues),
    }
    payload["issues"] = [issue.as_dict() for issue in issues]
    return payload


def _binding_rows(report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = report.get("bindings") or report.get("snapshot_bindings") or report.get("snapshots")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _json_mapping_rows(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list | tuple):
        return []
    return [
        {str(key): _json_value(item) for key, item in row.items()}
        for row in value
        if isinstance(row, Mapping)
    ]


def _runtime_blockers(
    report: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[DataForgeSnapshotBindingIssue]]:
    raw_blockers = report.get("blockers") or report.get("runtime_blockers")
    if not isinstance(raw_blockers, list):
        return [], []
    blockers: list[dict[str, Any]] = []
    issues: list[DataForgeSnapshotBindingIssue] = []
    for index, raw_blocker in enumerate(raw_blockers, start=1):
        if not isinstance(raw_blocker, Mapping):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_runtime_blocker_invalid",
                    role="report",
                    field=f"blockers[{index}]",
                    message="Data Forge runtime blocker must be a mapping.",
                )
            )
            continue
        blocker = {str(key): _json_value(value) for key, value in raw_blocker.items()}
        blockers.append(blocker)
        if not _clean_text(blocker.get("code")):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_runtime_blocker_code_missing",
                    role="report",
                    field=f"blockers[{index}].code",
                    message="Data Forge runtime blocker is missing a code.",
                )
            )
        if not _clean_text(blocker.get("message") or blocker.get("downstream_impact")):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_runtime_blocker_message_missing",
                    role="report",
                    field=f"blockers[{index}].message",
                    message="Data Forge runtime blocker is missing a message.",
                )
            )
        if _clean_text(blocker.get("provenance_kind")) != "runtime_blocker":
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_runtime_blocker_provenance_invalid",
                    role="report",
                    field=f"blockers[{index}].provenance_kind",
                    message=(
                        "Data Forge blockers must be emitted with provenance_kind=runtime_blocker."
                    ),
                    value=blocker.get("provenance_kind"),
                )
            )
        evidence_ref = _clean_text(blocker.get("evidence_ref") or blocker.get("cas_ref"))
        if not _looks_artifact_ref(evidence_ref):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_runtime_blocker_evidence_ref_missing",
                    role="report",
                    field=f"blockers[{index}].evidence_ref",
                    message=("Data Forge runtime blocker must cite a CAS/artifact evidence ref."),
                    value=evidence_ref,
                )
            )
        runtime_event_ref = _clean_text(blocker.get("runtime_event_ref"))
        if not _looks_runtime_event_ref(runtime_event_ref):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_runtime_blocker_event_ref_missing",
                    role="report",
                    field=f"blockers[{index}].runtime_event_ref",
                    message="Data Forge runtime blocker must cite a runtime event ref.",
                    value=runtime_event_ref,
                )
            )
    return blockers, issues


def _binding_issues(
    *,
    binding: Mapping[str, Any],
    role: str,
    now: datetime,
) -> list[DataForgeSnapshotBindingIssue]:
    issues: list[DataForgeSnapshotBindingIssue] = []
    expected_surface = DATA_FORGE_SNAPSHOT_ROLE_SURFACES.get(role)
    surface = _clean_text(binding.get("read_api_surface"))
    module = _clean_text(binding.get("read_api_module"))
    snapshot_id = _clean_text(binding.get("snapshot_id"))

    if role not in REQUIRED_DATA_FORGE_SNAPSHOT_ROLES:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_role_unknown",
                role=role,
                field="role",
                message=(
                    "Data Forge snapshot binding role must be one of legal, catalog, "
                    "academic, or domain."
                ),
                value=role,
            )
        )
    if not snapshot_id:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_id_missing",
                role=role,
                field="snapshot_id",
                message="Data Forge snapshot binding is missing snapshot_id.",
            )
        )
    issues.extend(_official_identity_issues(binding=binding, role=role))

    if not surface:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_read_api_surface_missing",
                role=role,
                field="read_api_surface",
                message="Data Forge snapshot binding is missing read_api_surface.",
            )
        )
    elif surface not in available_surfaces():
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_read_api_surface_unknown",
                role=role,
                field="read_api_surface",
                message=f"Data Forge read_api surface {surface!r} is not registered.",
                value=surface,
            )
        )
    elif expected_surface is not None and surface != expected_surface:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_read_api_surface_mismatch",
                role=role,
                field="read_api_surface",
                message=(
                    f"Data Forge role {role!r} must bind to read_api surface {expected_surface!r}."
                ),
                value=surface,
            )
        )
    elif module and module != surface_module(surface):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_read_api_module_mismatch",
                role=role,
                field="read_api_module",
                message=(
                    f"Data Forge read_api module for surface {surface!r} does not "
                    "match the registered surface module."
                ),
                value=module,
            )
        )

    issues.extend(_manifest_issues(binding=binding, role=role))
    issues.extend(_artifact_issues(binding=binding, role=role))
    issues.extend(_quality_gate_issues(binding=binding, role=role))
    issues.extend(_provenance_manifest_issues(binding=binding, role=role))
    issues.extend(_lineage_issues(binding=binding, role=role))
    issues.extend(_claim_requirement_issues(binding=binding, role=role))
    freshness_issue = _freshness_issue(binding=binding, role=role, now=now)
    if freshness_issue is not None:
        issues.append(freshness_issue)
    return issues


def _official_identity_issues(
    *,
    binding: Mapping[str, Any],
    role: str,
) -> list[DataForgeSnapshotBindingIssue]:
    issues: list[DataForgeSnapshotBindingIssue] = []
    release_id = _clean_text(binding.get("release_id"))
    release_manifest_ref = _clean_text(binding.get("release_manifest_ref"))
    merkle = _clean_text(binding.get("merkle_root") or binding.get("merkle_hash"))
    data_hash = _clean_text(binding.get("data_hash") or binding.get("content_hash"))
    read_api_identity = _clean_text(binding.get("read_api_identity"))
    surface = _clean_text(binding.get("read_api_surface"))
    runtime_event_ref = _clean_text(
        binding.get("runtime_event_ref") or binding.get("release_event_ref")
    )
    if not release_id:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_release_id_missing",
                role=role,
                field="release_id",
                message="Data Forge snapshot binding is missing official release_id.",
            )
        )
    if _looks_local_path(release_manifest_ref):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_release_manifest_local_path_substitution",
                role=role,
                field="release_manifest_ref",
                message=(
                    "Data Forge release manifest authority must be a CAS/artifact "
                    "reference, not a local filesystem path."
                ),
                value=release_manifest_ref,
            )
        )
    elif not _looks_artifact_ref(release_manifest_ref):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_release_manifest_ref_missing",
                role=role,
                field="release_manifest_ref",
                message="Data Forge snapshot binding is missing release manifest identity.",
            )
        )
    if not _looks_sha256_hex(merkle):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_merkle_root_missing",
                role=role,
                field="merkle_root",
                message="Data Forge snapshot binding is missing a sha256 Merkle root.",
                value=merkle,
            )
        )
    if _looks_local_path(data_hash):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_data_hash_local_path_substitution",
                role=role,
                field="data_hash",
                message=(
                    "Data Forge snapshot data hash must be hash identity, not a local "
                    "filesystem path."
                ),
                value=data_hash,
            )
        )
    elif not _looks_hash_ref(data_hash):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_data_hash_missing",
                role=role,
                field="data_hash",
                message="Data Forge snapshot binding is missing data hash identity.",
                value=data_hash,
            )
        )
    if not read_api_identity:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_read_api_identity_missing",
                role=role,
                field="read_api_identity",
                message="Data Forge snapshot binding is missing read_api_identity.",
            )
        )
    elif surface and not read_api_identity.startswith(f"{surface}@"):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_read_api_identity_mismatch",
                role=role,
                field="read_api_identity",
                message="Data Forge read_api_identity must be scoped to read_api_surface.",
                value=read_api_identity,
            )
        )
    if not _looks_runtime_event_ref(runtime_event_ref):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_runtime_event_ref_missing",
                role=role,
                field="runtime_event_ref",
                message="Data Forge snapshot binding is missing a persisted runtime event ref.",
                value=runtime_event_ref,
            )
        )
    return issues


def _manifest_issues(
    *,
    binding: Mapping[str, Any],
    role: str,
) -> list[DataForgeSnapshotBindingIssue]:
    issues: list[DataForgeSnapshotBindingIssue] = []
    manifest_ref = _clean_text(binding.get("manifest_ref"))
    manifest_artifact_id = _clean_text(
        binding.get("manifest_artifact_id") or binding.get("manifest_artifact_ref")
    )
    manifest_path = _clean_text(binding.get("manifest_path"))
    if _looks_local_path(manifest_ref) or (not manifest_ref and _looks_local_path(manifest_path)):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_manifest_local_path_substitution",
                role=role,
                field="manifest_ref",
                message=(
                    "Data Forge snapshot manifest authority must be a CAS/artifact "
                    "reference, not a local filesystem path."
                ),
                value=manifest_ref or manifest_path,
            )
        )
    if not _looks_artifact_ref(manifest_ref) and not _looks_artifact_ref(manifest_artifact_id):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_manifest_ref_missing",
                role=role,
                field="manifest_ref",
                message="Data Forge snapshot binding is missing manifest CAS/artifact identity.",
            )
        )
    return issues


def _artifact_issues(
    *,
    binding: Mapping[str, Any],
    role: str,
) -> list[DataForgeSnapshotBindingIssue]:
    refs = _ref_list(binding.get("artifact_ids") or binding.get("artifact_refs"))
    snapshot_ref = _clean_text(binding.get("snapshot_ref"))
    if _looks_local_path(snapshot_ref):
        return [
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_ref_local_path_substitution",
                role=role,
                field="snapshot_ref",
                message=(
                    "Data Forge snapshot identity must be a CAS/artifact reference, "
                    "not a local filesystem path."
                ),
                value=snapshot_ref,
            )
        ]
    issues: list[DataForgeSnapshotBindingIssue] = []
    if not _looks_artifact_ref(snapshot_ref):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_ref_missing",
                role=role,
                field="snapshot_ref",
                message="Data Forge snapshot binding is missing snapshot_ref.",
            )
        )
    if not refs:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_artifact_ids_missing",
                role=role,
                field="artifact_ids",
                message="Data Forge snapshot binding is missing published artifact ids.",
            )
        )
        return issues
    for ref in refs:
        if _looks_local_path(ref):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_artifact_local_path_substitution",
                    role=role,
                    field="artifact_ids",
                    message=(
                        "Data Forge snapshot artifact identities must be CAS/artifact "
                        "references, not local filesystem paths."
                    ),
                    value=ref,
                )
            )
        elif not _looks_artifact_ref(ref):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_artifact_id_invalid",
                    role=role,
                    field="artifact_ids",
                    message="Data Forge snapshot artifact id is not a recognized artifact ref.",
                    value=ref,
                )
            )
    return issues


def _quality_gate_issues(
    *,
    binding: Mapping[str, Any],
    role: str,
) -> list[DataForgeSnapshotBindingIssue]:
    raw_gates = binding.get("quality_gates") or binding.get("quality_gate_refs")
    if not isinstance(raw_gates, list) or not raw_gates:
        return [
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_quality_gate_missing",
                role=role,
                field="quality_gates",
                message="Data Forge snapshot binding is missing quality gate evidence.",
            )
        ]
    issues: list[DataForgeSnapshotBindingIssue] = []
    for index, raw_gate in enumerate(raw_gates, start=1):
        if isinstance(raw_gate, Mapping):
            gate = raw_gate
            status = str(gate.get("status") or gate.get("result") or "").casefold()
            ref = _clean_text(
                gate.get("artifact_id") or gate.get("artifact_ref") or gate.get("quality_gate_ref")
            )
            name = _clean_text(gate.get("name")) or f"quality_gates[{index}]"
        else:
            status = "pass"
            ref = _clean_text(raw_gate)
            name = f"quality_gates[{index}]"
        if status not in _PASS_STATUSES:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_quality_gate_failed",
                    role=role,
                    field=f"quality_gates[{index}].status",
                    message=f"Data Forge snapshot quality gate {name!r} is not passing.",
                    value=status,
                )
            )
        if _looks_local_path(ref):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_quality_gate_local_path_substitution",
                    role=role,
                    field=f"quality_gates[{index}].artifact_id",
                    message=(
                        "Data Forge quality gate identity must be a CAS/artifact "
                        "reference, not a local filesystem path."
                    ),
                    value=ref,
                )
            )
        elif not _looks_artifact_ref(ref):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_quality_gate_artifact_missing",
                    role=role,
                    field=f"quality_gates[{index}].artifact_id",
                    message=(
                        f"Data Forge snapshot quality gate {name!r} is missing an "
                        "artifact identity."
                    ),
                )
            )
    return issues


def _lineage_issues(
    *,
    binding: Mapping[str, Any],
    role: str,
) -> list[DataForgeSnapshotBindingIssue]:
    issues: list[DataForgeSnapshotBindingIssue] = []
    prov = binding.get("prov") or binding.get("prov_lineage")
    openlineage = binding.get("openlineage") or binding.get("openlineage_lineage")
    if not isinstance(prov, Mapping):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_prov_lineage_missing",
                role=role,
                field="prov",
                message="Data Forge snapshot binding is missing PROV lineage.",
            )
        )
    else:
        missing = [
            field for field in ("entity", "activity", "agent") if not _clean_text(prov.get(field))
        ]
        if missing:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_prov_lineage_incomplete",
                    role=role,
                    field="prov",
                    message="Data Forge PROV lineage is missing entity, activity, or agent.",
                    value=missing,
                )
            )
    if not isinstance(openlineage, Mapping):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_openlineage_missing",
                role=role,
                field="openlineage",
                message="Data Forge snapshot binding is missing OpenLineage lineage.",
            )
        )
    else:
        job = openlineage.get("job")
        run = openlineage.get("run")
        outputs = openlineage.get("outputs")
        if not _clean_text(openlineage.get("namespace")):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_openlineage_namespace_missing",
                    role=role,
                    field="openlineage.namespace",
                    message="Data Forge OpenLineage payload is missing namespace.",
                )
            )
        if not isinstance(job, Mapping) or not _clean_text(job.get("name")):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_openlineage_job_missing",
                    role=role,
                    field="openlineage.job",
                    message="Data Forge OpenLineage payload is missing job identity.",
                )
            )
        if not isinstance(run, Mapping) or not _clean_text(run.get("runId")):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_openlineage_run_missing",
                    role=role,
                    field="openlineage.run",
                    message="Data Forge OpenLineage payload is missing run identity.",
                )
            )
        if not isinstance(outputs, list) or not outputs:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_openlineage_outputs_missing",
                    role=role,
                    field="openlineage.outputs",
                    message="Data Forge OpenLineage payload is missing output datasets.",
                )
            )
        elif not _openlineage_outputs_have_hash_facets(outputs):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_openlineage_hash_facets_missing",
                    role=role,
                    field="openlineage.outputs[].facets",
                    message=(
                        "Data Forge OpenLineage outputs must preserve dataHash and "
                        "merkleRoot facets."
                    ),
                )
            )
    return issues


def _claim_requirement_issues(
    *,
    binding: Mapping[str, Any],
    role: str,
) -> list[DataForgeSnapshotBindingIssue]:
    rows = _claim_requirement_rows(binding)
    if not rows:
        return [
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_claim_requirement_binding_missing",
                role=role,
                field="claim_requirement_bindings",
                message=(
                    "Data Forge snapshot binding is missing claim requirement bindings; "
                    "file availability cannot satisfy closeout-grade data authority."
                ),
            )
        ]

    issues: list[DataForgeSnapshotBindingIssue] = []
    authority_refs = set(_binding_authority_refs(binding))
    for index, row in enumerate(rows, start=1):
        claim_id = _clean_text(row.get("claim_id"))
        requirement_id = _clean_text(row.get("requirement_id"))
        requirement_kind = _clean_text(row.get("requirement_kind"))
        authority_level = _clean_text(row.get("authority_level"))
        time_role = _clean_text(row.get("time_role"))
        supported_by = _ref_list(row.get("supported_by") or row.get("supported_by_refs"))
        lifecycle_refs = _ref_list(row.get("lifecycle_dependency_refs"))
        if not claim_id:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_claim_requirement_claim_id_missing",
                    role=role,
                    field=f"claim_requirement_bindings[{index}].claim_id",
                    message="Data Forge claim requirement binding is missing claim_id.",
                )
            )
        if not requirement_id:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_claim_requirement_id_missing",
                    role=role,
                    field=f"claim_requirement_bindings[{index}].requirement_id",
                    message="Data Forge claim requirement binding is missing requirement_id.",
                )
            )
        if not requirement_kind:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_claim_requirement_kind_missing",
                    role=role,
                    field=f"claim_requirement_bindings[{index}].requirement_kind",
                    message=("Data Forge claim requirement binding is missing requirement_kind."),
                )
            )
        elif requirement_kind.casefold() in _BROAD_REQUIREMENT_KINDS:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_claim_requirement_broad_label",
                    role=role,
                    field=f"claim_requirement_bindings[{index}].requirement_kind",
                    message=(
                        "Broad dataset labels are context only and cannot satisfy "
                        "claim data requirements."
                    ),
                    value=requirement_kind,
                )
            )
        if not authority_level or authority_level.casefold() in {
            "context",
            "context_only",
        }:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_claim_requirement_authority_level_missing",
                    role=role,
                    field=f"claim_requirement_bindings[{index}].authority_level",
                    message=(
                        "Data Forge claim requirement binding must declare a non-context "
                        "authority level."
                    ),
                    value=authority_level,
                )
            )
        if not time_role or time_role.casefold() not in _TIME_ROLES:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_claim_requirement_time_role_missing",
                    role=role,
                    field=f"claim_requirement_bindings[{index}].time_role",
                    message=(
                        "Data Forge claim requirement binding must declare an explicit time role."
                    ),
                    value=time_role,
                )
            )
        if not supported_by:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_claim_requirement_support_ref_missing",
                    role=role,
                    field=f"claim_requirement_bindings[{index}].supported_by",
                    message=(
                        "Data Forge claim requirement binding must cite snapshot, "
                        "manifest, or artifact refs."
                    ),
                )
            )
        for ref in supported_by:
            if _looks_local_path(ref) or ref.casefold() in {
                "dataset",
                "datasets",
                "bundle",
            }:
                issues.append(
                    DataForgeSnapshotBindingIssue(
                        code="data_forge_snapshot_claim_requirement_broad_label",
                        role=role,
                        field=f"claim_requirement_bindings[{index}].supported_by",
                        message=(
                            "Claim requirement support must cite official Data Forge "
                            "artifact identity, not a broad dataset label."
                        ),
                        value=ref,
                    )
                )
            elif not _looks_artifact_ref(ref) or ref not in authority_refs:
                issues.append(
                    DataForgeSnapshotBindingIssue(
                        code="data_forge_snapshot_claim_requirement_support_ref_invalid",
                        role=role,
                        field=f"claim_requirement_bindings[{index}].supported_by",
                        message=(
                            "Claim requirement support ref must be one of the official "
                            "snapshot, manifest, release, or artifact refs in the binding."
                        ),
                        value=ref,
                    )
                )
        if not lifecycle_refs:
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_claim_requirement_lifecycle_ref_missing",
                    role=role,
                    field=f"claim_requirement_bindings[{index}].lifecycle_dependency_refs",
                    message=(
                        "Data Forge claim requirement binding must cite lifecycle "
                        "dependency refs for reissue checks."
                    ),
                )
            )
        for ref in lifecycle_refs:
            if not _looks_runtime_event_ref(ref):
                issues.append(
                    DataForgeSnapshotBindingIssue(
                        code="data_forge_snapshot_claim_requirement_lifecycle_ref_invalid",
                        role=role,
                        field=f"claim_requirement_bindings[{index}].lifecycle_dependency_refs",
                        message="Lifecycle dependency refs must be event or artifact refs.",
                        value=ref,
                    )
                )
    return issues


def official_data_forge_snapshot_for_claim(
    report: Mapping[str, Any] | None,
    *,
    claim_id: str,
    requirement_id: str | None = None,
    now: datetime | None = None,
) -> OfficialSnapshotAnswer:
    """Return the official Data Forge snapshot satisfying a claim requirement."""

    normalized = normalize_data_forge_snapshot_binding_report(
        report,
        now=_official_snapshot_evaluation_time(report, now=now),
    )
    issues_by_role: dict[str, str] = {}
    for raw_issue in normalized.get("issues", []):
        if not isinstance(raw_issue, Mapping):
            continue
        role = _clean_text(raw_issue.get("role"))
        code = _clean_text(raw_issue.get("code"))
        if role and code:
            issues_by_role.setdefault(role, code)

    for binding in _binding_rows(normalized):
        role = _clean_text(binding.get("role"))
        answer = _official_snapshot_answer_from_binding(
            binding,
            claim_id=claim_id,
            requirement_id=requirement_id,
            blocked_reason=issues_by_role.get(role or ""),
        )
        if answer is not None:
            return answer
    return OfficialSnapshotAnswer(
        status="not_found",
        claim_id=claim_id,
        requirement_id=requirement_id,
        reason="claim_requirement_binding_missing",
    )


def _official_snapshot_evaluation_time(
    report: Mapping[str, Any] | None,
    *,
    now: datetime | None,
) -> datetime | None:
    if now is not None:
        return _utc(now)
    if not isinstance(report, Mapping):
        return None
    return _parse_datetime(report.get("observed_at"))


def _official_snapshot_answer_from_binding(
    binding: Mapping[str, Any],
    *,
    claim_id: str,
    requirement_id: str | None = None,
    blocked_reason: str | None = None,
) -> OfficialSnapshotAnswer | None:
    for row in _claim_requirement_rows(binding):
        row_claim_id = _clean_text(row.get("claim_id"))
        row_requirement_id = _clean_text(row.get("requirement_id"))
        if row_claim_id != claim_id:
            continue
        if requirement_id is not None and row_requirement_id != requirement_id:
            continue
        return OfficialSnapshotAnswer(
            status="blocked" if blocked_reason else "satisfied",
            claim_id=claim_id,
            requirement_id=requirement_id or row_requirement_id,
            role=_clean_text(binding.get("role")),
            corpus_id=_clean_text(binding.get("corpus_id")),
            snapshot_id=_clean_text(binding.get("snapshot_id")),
            snapshot_ref=_clean_text(binding.get("snapshot_ref")),
            data_hash=_clean_text(binding.get("data_hash")),
            creation_time=_clean_text(binding.get("creation_time")),
            lineage_refs=tuple(_ref_list(binding.get("lineage_refs"))),
            quality_gates=tuple(_json_mapping_rows(binding.get("quality_gates"))),
            builder_revision=_clean_text(binding.get("builder_revision")),
            transform_lineage=tuple(_json_mapping_rows(binding.get("transform_lineage"))),
            supported_by=tuple(_ref_list(row.get("supported_by"))),
            lifecycle_dependency_refs=tuple(_ref_list(row.get("lifecycle_dependency_refs"))),
            reason=blocked_reason,
        )
    return None


def _provenance_manifest_issues(
    *,
    binding: Mapping[str, Any],
    role: str,
) -> list[DataForgeSnapshotBindingIssue]:
    issues: list[DataForgeSnapshotBindingIssue] = []
    corpus_id = _clean_text(binding.get("corpus_id"))
    provenance_manifest_ref = _clean_text(binding.get("provenance_manifest_ref"))
    creation_time = binding.get("creation_time")
    lineage_refs = _ref_list(binding.get("lineage_refs"))
    builder_revision = _clean_text(binding.get("builder_revision"))
    transform_lineage = binding.get("transform_lineage")

    if not corpus_id:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_corpus_id_missing",
                role=role,
                field="corpus_id",
                message="Data Forge snapshot provenance manifest is missing corpus_id.",
            )
        )
    if _looks_local_path(provenance_manifest_ref):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_provenance_manifest_local_path_substitution",
                role=role,
                field="provenance_manifest_ref",
                message=(
                    "Data Forge provenance manifest authority must be a CAS/artifact "
                    "reference, not a local filesystem path."
                ),
                value=provenance_manifest_ref,
            )
        )
    elif not _looks_artifact_ref(provenance_manifest_ref):
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_provenance_manifest_ref_missing",
                role=role,
                field="provenance_manifest_ref",
                message=(
                    "Data Forge snapshot binding is missing durable provenance manifest identity."
                ),
                value=provenance_manifest_ref,
            )
        )
    if _parse_datetime(creation_time) is None:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_creation_time_missing",
                role=role,
                field="creation_time",
                message=("Data Forge provenance manifest must preserve snapshot creation_time."),
                value=creation_time,
            )
        )
    if not lineage_refs:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_lineage_refs_missing",
                role=role,
                field="lineage_refs",
                message=("Data Forge provenance manifest must preserve source lineage refs."),
            )
        )
    for index, ref in enumerate(lineage_refs, start=1):
        if _looks_local_path(ref):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_lineage_ref_local_path_substitution",
                    role=role,
                    field=f"lineage_refs[{index}]",
                    message=(
                        "Data Forge lineage refs must be artifact/event refs, not local "
                        "filesystem paths."
                    ),
                    value=ref,
                )
            )
        elif not _looks_lineage_ref(ref):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_lineage_ref_invalid",
                    role=role,
                    field=f"lineage_refs[{index}]",
                    message="Data Forge lineage ref is not a recognized durable ref.",
                    value=ref,
                )
            )
    if not builder_revision:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_builder_revision_missing",
                role=role,
                field="builder_revision",
                message=("Data Forge provenance manifest is missing builder_revision."),
            )
        )
    if not isinstance(transform_lineage, list) or not transform_lineage:
        issues.append(
            DataForgeSnapshotBindingIssue(
                code="data_forge_snapshot_transform_lineage_missing",
                role=role,
                field="transform_lineage",
                message=("Data Forge provenance manifest is missing transform lineage."),
            )
        )
        return issues
    for index, step in enumerate(transform_lineage, start=1):
        if not isinstance(step, Mapping):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_transform_lineage_step_invalid",
                    role=role,
                    field=f"transform_lineage[{index}]",
                    message="Data Forge transform lineage step must be a mapping.",
                )
            )
            continue
        if not _clean_text(step.get("step_id")):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_transform_lineage_step_id_missing",
                    role=role,
                    field=f"transform_lineage[{index}].step_id",
                    message="Data Forge transform lineage step is missing step_id.",
                )
            )
        if not _clean_text(step.get("operation")):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_transform_lineage_operation_missing",
                    role=role,
                    field=f"transform_lineage[{index}].operation",
                    message="Data Forge transform lineage step is missing operation.",
                )
            )
        if not _ref_list(step.get("input_refs")) and not _ref_list(step.get("output_refs")):
            issues.append(
                DataForgeSnapshotBindingIssue(
                    code="data_forge_snapshot_transform_lineage_refs_missing",
                    role=role,
                    field=f"transform_lineage[{index}]",
                    message=("Data Forge transform lineage step must cite input or output refs."),
                )
            )
    return issues


def _freshness_issue(
    *,
    binding: Mapping[str, Any],
    role: str,
    now: datetime,
) -> DataForgeSnapshotBindingIssue | None:
    published_at = _parse_datetime(
        binding.get("published_at") or binding.get("snapshot_created_at") or binding.get("as_of")
    )
    if published_at is None:
        return DataForgeSnapshotBindingIssue(
            code="data_forge_snapshot_freshness_missing",
            role=role,
            field="published_at",
            message="Data Forge snapshot binding is missing freshness timestamp.",
        )
    ttl_seconds = _positive_int(
        binding.get("freshness_ttl_seconds")
        or binding.get("max_age_seconds")
        or DEFAULT_DATA_FORGE_SNAPSHOT_TTL_SECONDS
    )
    if ttl_seconds is None:
        ttl_seconds = DEFAULT_DATA_FORGE_SNAPSHOT_TTL_SECONDS
    if published_at + timedelta(seconds=ttl_seconds) < now:
        return DataForgeSnapshotBindingIssue(
            code="data_forge_snapshot_stale",
            role=role,
            field="published_at",
            message="Data Forge snapshot binding is stale for its freshness TTL.",
            value=published_at.isoformat(),
        )
    return None


def _normalize_binding_surface(binding: dict[str, Any]) -> None:
    role = _clean_text(binding.get("role"))
    surface = _clean_text(binding.get("read_api_surface"))
    if (
        surface
        and not _clean_text(binding.get("read_api_module"))
        and surface in available_surfaces()
    ):
        binding["read_api_module"] = surface_module(surface)
    elif not surface and role in DATA_FORGE_SNAPSHOT_ROLE_SURFACES:
        expected = DATA_FORGE_SNAPSHOT_ROLE_SURFACES[role]
        binding["read_api_surface"] = expected
        binding["read_api_module"] = surface_module(expected)


def _normalize_binding_report_defaults(
    binding: dict[str, Any],
    report: Mapping[str, Any],
) -> None:
    for field in ("release_id", "release_manifest_ref"):
        if not _clean_text(binding.get(field)) and _clean_text(report.get(field)):
            binding[field] = report[field]
    surface = _clean_text(binding.get("read_api_surface"))
    snapshot_id = _clean_text(binding.get("snapshot_id"))
    if surface and snapshot_id and not _clean_text(binding.get("read_api_identity")):
        binding["read_api_identity"] = f"{surface}@{snapshot_id}"


def _claim_requirement_rows(binding: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = binding.get("claim_requirement_bindings") or binding.get("claim_requirements")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _binding_authority_refs(binding: Mapping[str, Any]) -> tuple[str, ...]:
    refs: list[str] = []
    for field in (
        "snapshot_ref",
        "manifest_ref",
        "manifest_artifact_id",
        "manifest_artifact_ref",
        "release_manifest_ref",
        "provenance_manifest_ref",
        "data_hash",
    ):
        refs.extend(_ref_list(binding.get(field)))
    refs.extend(_ref_list(binding.get("artifact_ids") or binding.get("artifact_refs")))
    refs.extend(_ref_list(binding.get("quality_gates") or binding.get("quality_gate_refs")))
    return tuple(dict.fromkeys(ref for ref in refs if _looks_artifact_ref(ref)))


def _ref_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [_clean_text(value) or ""]
    if not isinstance(value, list | tuple):
        return []
    refs: list[str] = []
    for item in value:
        if isinstance(item, str):
            ref = _clean_text(item)
        elif isinstance(item, Mapping):
            ref = _clean_text(
                item.get("artifact_id")
                or item.get("artifact_ref")
                or item.get("ref")
                or item.get("uri")
            )
        else:
            ref = None
        if ref:
            refs.append(ref)
    return refs


def _openlineage_outputs_have_hash_facets(outputs: Sequence[object]) -> bool:
    for output in outputs:
        if not isinstance(output, Mapping):
            continue
        facets = output.get("facets")
        if not isinstance(facets, Mapping):
            continue
        if isinstance(facets.get("dataHash"), Mapping) and isinstance(
            facets.get("merkleRoot"), Mapping
        ):
            return True
    return False


def _looks_artifact_ref(value: object) -> bool:
    text = _clean_text(value)
    if text is None:
        return False
    if text.startswith("sha256:") and len(text) == 71:
        return all(char in "0123456789abcdef" for char in text.removeprefix("sha256:"))
    if text.startswith("cas://sha256/") and len(text) == 77:
        return all(char in "0123456789abcdef" for char in text.removeprefix("cas://sha256/"))
    return text.startswith("artifact://")


def _looks_hash_ref(value: object) -> bool:
    text = _clean_text(value)
    if text is None:
        return False
    return _looks_artifact_ref(text) or _looks_sha256_hex(text)


def _looks_sha256_hex(value: object) -> bool:
    text = _clean_text(value)
    if text is None:
        return False
    if text.startswith("sha256:"):
        text = text.removeprefix("sha256:")
    return len(text) == 64 and all(char in "0123456789abcdef" for char in text)


def _looks_runtime_event_ref(value: object) -> bool:
    text = _clean_text(value)
    if text is None:
        return False
    return _looks_artifact_ref(text) or text.startswith("event://")


def _looks_lineage_ref(value: object) -> bool:
    text = _clean_text(value)
    if text is None:
        return False
    return (
        _looks_artifact_ref(text)
        or text.startswith("event://")
        or text.startswith("lineage:")
        or text.startswith("prov:")
        or text.startswith("openlineage:")
    )


def _looks_local_path(value: object) -> bool:
    text = _clean_text(value)
    if text is None:
        return False
    lowered = text.casefold()
    return lowered.startswith(_LOCAL_PATH_PREFIXES) or lowered.startswith(
        ("tests/", "tmp/", "var/folders/")
    )


def _parse_datetime(value: object) -> datetime | None:
    text = _clean_text(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _positive_int(value: object) -> int | None:
    try:
        parsed = int(value)
    except TypeError, ValueError:
        return None
    return parsed if parsed > 0 else None


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or len(text) > 512 or any(char in text for char in "\r\n\t"):
        return None
    return text


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return _utc_now()
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _json_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_value(item) for item in value]
    return value


def _authority_envelope() -> dict[str, tuple[str, ...] | str]:
    return {
        "authority_role": "producer_authority",
        "provenance_kind": "runtime_emitted",
        "authoritative_for": (
            "official_snapshot_identity",
            "release_manifest_identity",
            "read_api_identity",
            "merkle_and_data_hashes",
            "quality_gate_results",
            "prov_openlineage_lineage",
            "claim_requirement_bindings",
        ),
        "may_not_use_for": (
            "claim_support",
            "legal_authority",
            "method_validity",
            "academic_support_strength",
            "participation_representativeness",
            "source_family_satisfaction_without_fabric_binding",
        ),
    }


__all__ = [
    "DATA_FORGE_SNAPSHOT_BINDING_FILE",
    "DATA_FORGE_SNAPSHOT_BINDING_GATE",
    "DATA_FORGE_SNAPSHOT_BINDING_REPORT_KEY",
    "DATA_FORGE_SNAPSHOT_BINDING_SCHEMA_VERSION",
    "RECORDED_PANEL_BINDING_SCHEMA_VERSION",
    "REQUIRED_DATA_FORGE_SNAPSHOT_ROLES",
    "WORKSPACE_MEASUREMENT_ROOT_SCHEMA_VERSION",
    "WORKSPACE_RECORDED_PANEL_SCHEMA_VERSION",
    "CatalogGraphProtocol",
    "MeasurementRootBindingError",
    "MeasurementRootProducer",
    "RecordedPanelBindingReceipt",
    "RecordedPanelMethodInput",
    "RecordedPanelRecipe",
    "RecordedPanelSource",
    "ResolvedMeasurementRootEvidence",
    "admit_measurement_root_to_substrate_registry",
    "build_default_workspace_catalog_graph",
    "data_forge_snapshot_binding_scorecard_gates",
    "normalize_data_forge_snapshot_binding_report",
    "official_data_forge_snapshot_for_claim",
    "produce_phase2_recorded_panel_measurement_root",
    "produce_recorded_panel_method_input",
    "resolve_measurement_root_evidence",
    "source_requirement_for_catalog_binding",
    "verify_recorded_panel_method_input",
]
