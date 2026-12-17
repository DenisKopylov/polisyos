"""Development-only paid MethodJob work selected by an admitted NL source."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Literal, cast

from pydantic import BaseModel, ConfigDict

from polisyos.core.artifacts import (
    FileSystemCAS,
    read_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.backends.config import ArtifactStoreConfig, build_artifact_store
from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.scientist import (
    LocalMethodJobProvider,
    PaidMethodJobExecutor,
    PaidMethodJobOutcome,
)
from polisyos.scientist.compute import JobSpec

if TYPE_CHECKING:
    from collections.abc import Callable
    from decimal import Decimal
    from pathlib import Path

    from polisyos.core.contracts import DataSourceBinding
    from polisyos.scientist.orchestration.engine import (
        BudgetLedgerProducerRunBinding,
        BudgetMiddleware,
    )


class LocalPaidMethodJobWork(BaseModel):
    """Contain an immutable tariff and MethodJob definition selected by the runtime owner."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    ARTIFACT_KIND: ClassVar[str] = "runtime.local_paid_methodjob_work"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.LocalPaidMethodJobWork"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    schema_version: Literal["1.0"] = "1.0"
    tariff_ref: SelectedArtifactRef
    spec: JobSpec


@dataclass(frozen=True, slots=True)
class LocalPaidMethodJobProfile:
    """Select one exact local candidate job against the scoped input snapshot."""

    tenant_id: str
    cell_id: str
    data_snapshot_ref: SelectedArtifactRef
    work_ref: SelectedArtifactRef
    provider: LocalMethodJobProvider

    def __post_init__(self) -> None:
        if not all(
            type(value) is str and value and value == value.strip()
            for value in (self.tenant_id, self.cell_id)
        ):
            raise ValueError("local_paid_methodjob_requires_exact_scope")
        if (
            type(self.data_snapshot_ref) is not SelectedArtifactRef
            or self.data_snapshot_ref.kind != "fabric.data_snapshot"
            or type(self.work_ref) is not SelectedArtifactRef
            or self.work_ref.kind != LocalPaidMethodJobWork.ARTIFACT_KIND
            or type(self.provider) is not LocalMethodJobProvider
        ):
            raise TypeError("local_paid_methodjob_profile_invalid")

    def run_for_admitted_source(
        self,
        *,
        run_binding: BudgetLedgerProducerRunBinding,
        data_source: DataSourceBinding | None,
        owner: BudgetMiddleware,
        cas_root: Path,
        verify_admission: Callable[[], None],
        request_limit_usd: Decimal | None = None,
    ) -> PaidMethodJobOutcome | None:
        """Apply the configured tariff through the ordinary live NL worker scope."""
        selected_snapshot = data_source.data_snapshot_ref if data_source is not None else None
        if (
            (run_binding.tenant_id, run_binding.cell_id, run_binding.profile_id)
            != (self.tenant_id, self.cell_id, "dev")
            or selected_snapshot is None
            or isinstance(selected_snapshot, str)
            or selected_snapshot.model_dump(mode="json")
            != self.data_snapshot_ref.model_dump(mode="json")
        ):
            return None

        def scoped_store(root: Path) -> FileSystemCAS:
            return cast(
                "FileSystemCAS",
                build_artifact_store(
                    ArtifactStoreConfig(backend="filesystem", root=str(root)),
                    tenant_id=self.tenant_id,
                    cell_id=self.cell_id,
                ),
            )

        verify_admission()
        store = scoped_store(cas_root)
        work = validate_core_model_json_artifact(LocalPaidMethodJobWork, store, self.work_ref)
        refs = {
            role: SelectedArtifactRef.model_validate(ref.model_dump(mode="python"), strict=True)
            for role, ref in work.spec.input_refs.items()
        }
        if refs.get("data_snapshot") != self.data_snapshot_ref:
            raise ValueError("local_paid_methodjob_work_snapshot_mismatch")
        candidate = refs.get("candidate")
        suite = refs.get("benchmark_suite")
        if candidate is None or suite is None:
            raise ValueError("local_paid_methodjob_work_missing_candidate_or_suite")
        method_state = read_core_json_artifact(store, candidate).value
        if type(method_state) is not dict or not method_state:
            raise ValueError("local_paid_methodjob_candidate_state_invalid")
        basis = {
            "schema_version": "runtime.local_paid_methodjob_basis.v1",
            "work_ref": self.work_ref.model_dump(mode="json"),
            "job_spec": work.spec.model_dump(mode="json", exclude_none=True),
            "candidate_ref": candidate.model_dump(mode="json"),
            "suite_ref": suite.model_dump(mode="json"),
            "method_state_fingerprint": fingerprint(
                method_state, canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False)
            ),
        }
        executor = PaidMethodJobExecutor(
            store=store,
            fresh_store_factory=lambda: scoped_store(cas_root),
            ledger=owner.require_file_ledger_for_compute(run_binding),
            producer_settlement_store=owner,
            run_binding=run_binding,
            tariff_ref=work.tariff_ref,
            provider=self.provider,
            verify_live_control_admission=verify_admission,
            request_limit_usd=request_limit_usd,
        )
        return executor.run_once(
            spec=work.spec,
            method_state=method_state,
            request_basis=basis,
            subject_refs=refs,
            cas_root=cas_root,
            store_factory=scoped_store,
        )
