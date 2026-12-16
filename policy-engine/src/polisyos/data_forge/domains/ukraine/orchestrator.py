"""Resumable orchestrator for the Ukraine Part B production build stack."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pandas as pd

import polisyos.data_forge.domains.ukraine.builders as _builders
from polisyos.data_forge.domains.ukraine.adapters import (
    RegistryEntityIdLookup,
    SourceExecutionContext,
    build_default_adapter_registry,
)
from polisyos.data_forge.domains.ukraine.builders.sources import ObservationStagePartialError
from polisyos.data_forge.domains.ukraine.manifests import (
    ArtifactRecord,
    BuildRunManifest,
    NormalizedArtifactManifest,
    PartAGateManifest,
    SkippedSourceManifest,
    ValidationFinding,
    _make_validation_finding,
    load_manifest,
    utc_now_iso,
    write_manifest,
)
from polisyos.data_forge.domains.ukraine.models import (
    PipelineConfig,
    StageId,
    build_default_pipeline_config,
)
from polisyos.data_forge.domains.ukraine.resources import (
    ResourceTracker,
    append_resource_usage,
    directory_size_gib,
    write_prometheus_metrics,
    write_stage_metrics,
)
from polisyos.data_forge.domains.ukraine.server import (
    BootstrapScriptRenderer,
    OpsCompositionRequiredError,
    PartAGateRunner,
    ServerCapabilityProbe,
    assert_server_execution_allowed,
    run_part_a_gate,
)
from polisyos.data_forge.kernel.io import ensure_dirs


class StageBlockedError(RuntimeError):
    """Raised when a requested stage is blocked by a missing prerequisite."""

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


def _new_run_id(stage_name: str) -> str:
    """Identify one attempt even when wall-clock seconds repeat or move backwards."""
    return f"{stage_name}_{int(time.time())}_{uuid4().hex}"


@dataclass(frozen=True)
class StageRunSummary:
    """Compact summary returned by the public orchestration methods."""

    manifest: BuildRunManifest

    @property
    def status(self) -> str:
        return self.manifest.status


def load_pipeline_config(
    config_path: Path | None = None,
    *,
    root: Path | None = None,
) -> PipelineConfig:
    """Load pipeline configuration from JSON or build the default config."""

    if config_path is None:
        return build_default_pipeline_config(root=root)
    payload = PipelineConfig.model_validate_json(config_path.read_text(encoding="utf-8"))
    if root is not None:
        payload.build_root.root = root
    return payload


class UkraineDataOrchestrator:
    """Server-only, resumable orchestration facade for Part B stages."""

    def __init__(
        self,
        config: PipelineConfig | None = None,
        *,
        repo_root: Path | None = None,
        workspace_root: Path | None = None,
        adapter_registry: dict[str, Any] | None = None,
        part_a_gate_runner: PartAGateRunner | None = None,
        bootstrap_script_renderer: BootstrapScriptRenderer | None = None,
        server_capability_probe: ServerCapabilityProbe | None = None,
    ) -> None:
        if repo_root is not None and workspace_root is not None and repo_root != workspace_root:
            raise ValueError("repo_root and workspace_root must refer to the same path")
        self.config = config or build_default_pipeline_config()
        self.workspace_root = workspace_root if workspace_root is not None else repo_root
        # ``repo_root`` remains a compatibility alias for existing callers and
        # receipts; new composition code should use the explicit name.
        self.repo_root = self.workspace_root
        self.adapter_registry = adapter_registry or build_default_adapter_registry()
        self.source_ctx = SourceExecutionContext(self.config.build_root)
        self.part_a_gate_runner = part_a_gate_runner
        self.bootstrap_script_renderer = bootstrap_script_renderer
        self.server_capability_probe = server_capability_probe

    def ensure_layout(self) -> None:
        build_root = self.config.build_root
        ensure_dirs(
            build_root.root,
            build_root.raw_dir,
            build_root.normalized_dir,
            build_root.runtime_dir,
            build_root.calibration_dir,
            build_root.bundles_dir,
            build_root.manifests_dir,
            build_root.tmp_dir,
            build_root.logs_dir,
            build_root.resolved_cas_root,
        )

    def stage_manifest_path(self, stage_id: StageId) -> Path:
        return self.config.build_root.manifests_dir / f"build_run_{stage_id.value}.json"

    def bootstrap_script_path(self) -> Path:
        return self.config.build_root.logs_dir / "bootstrap_server.sh"

    def write_bootstrap_script(self) -> Path:
        if self.bootstrap_script_renderer is None:
            raise OpsCompositionRequiredError(
                "Bootstrap commands require an Ops-owned renderer callback."
            )
        self.ensure_layout()
        path = self.bootstrap_script_path()
        path.write_text(
            self.bootstrap_script_renderer(self.config.server, self.config.build_root),
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def write_server_capability_manifest(self) -> Path:
        if self.server_capability_probe is None:
            raise OpsCompositionRequiredError(
                "Server capability probes require an Ops-owned callback."
            )
        self.ensure_layout()
        payload = self.server_capability_probe(self.config.server)
        return write_manifest(self.config.build_root.capability_manifest_path, payload)

    def _write_server_env_file(self) -> Path:
        self.ensure_layout()
        env_path = self.config.server.env_path
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.write_text(
            "\n".join(
                [
                    f"export {self.config.server.server_marker_env}=1",
                    f"export POLISYOS_UKRAINE_DATA_ROOT={self.config.server.storage_root}",
                    f"export POLISYOS_CAS_ROOT={self.config.build_root.resolved_cas_root}",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        return env_path

    @staticmethod
    def _log(message: str) -> None:
        pass

    def _materialize_source_inputs(
        self, stage_id: StageId
    ) -> tuple[list[ArtifactRecord], list[str]]:
        stage = self.config.stages[stage_id.value]
        if not stage.required_sources:
            return [], []
        inputs: list[ArtifactRecord] = []
        warnings: list[str] = []
        edr_manifest_path = (
            self.config.build_root.manifests_dir
            / "edr_current"
            / self.config.sources["edr_current"].manifest_name
        )
        identity_resolver: RegistryEntityIdLookup | None = None
        if edr_manifest_path.exists():
            edr_manifest = load_manifest(edr_manifest_path, NormalizedArtifactManifest)
            edr_frame = pd.read_parquet(edr_manifest.normalized_artifact.path)
            identity_resolver = RegistryEntityIdLookup(edr_frame)
        ordered_sources = list(stage.required_sources)
        if stage_id == StageId.D0_P0 and "edr_current" in ordered_sources:
            ordered_sources = ["edr_current"] + [
                item for item in ordered_sources if item != "edr_current"
            ]

        for source_id in ordered_sources:
            source = self.config.sources[source_id]
            adapter = self.adapter_registry[source.adapter_id]
            manifest_dir = self.config.build_root.manifests_dir / source_id
            normalized_manifest_path = manifest_dir / source.manifest_name
            normalized_artifact_path = (
                self.config.build_root.normalized_dir / source_id / source.normalized_artifact
            )
            if normalized_manifest_path.exists() and normalized_artifact_path.exists():
                self._log(f"reusing normalized source {source_id} from {normalized_artifact_path}")
                normalized_manifest = load_manifest(
                    normalized_manifest_path, NormalizedArtifactManifest
                )
                inputs.append(normalized_manifest.normalized_artifact)
                if source_id == "edr_current":
                    identity_resolver = RegistryEntityIdLookup(
                        pd.read_parquet(normalized_artifact_path)
                    )
                continue

            self._log(f"fetching source {source_id}")
            snapshot = adapter.fetch(source, self.source_ctx)
            if isinstance(snapshot, SkippedSourceManifest):
                warnings.append(f"{source_id}:{snapshot.reason}")
                if source.required:
                    raise RuntimeError(
                        f"required source {source_id} was skipped: {snapshot.reason}"
                    )
                continue
            self._log(f"normalizing source {source_id}")
            normalized_manifest = adapter.normalize(
                source,
                snapshot,
                self.source_ctx,
                identity_resolver=identity_resolver,
            )
            findings = adapter.validate(source, normalized_manifest)
            error_findings = [finding for finding in findings if finding.severity == "error"]
            if error_findings:
                joined = "; ".join(finding.message for finding in error_findings)
                raise RuntimeError(f"source validation failed for {source_id}: {joined}")
            self._log(
                f"normalized source {source_id}: rows={normalized_manifest.normalized_artifact.row_count} "
                f"path={normalized_artifact_path}"
            )
            inputs.append(normalized_manifest.normalized_artifact)
            if source_id == "edr_current":
                identity_resolver = RegistryEntityIdLookup(
                    pd.read_parquet(normalized_artifact_path)
                )
        return inputs, warnings

    def _load_stage_manifest(self, stage_id: StageId) -> BuildRunManifest | None:
        path = self.stage_manifest_path(stage_id)
        if not path.exists():
            return None
        return load_manifest(path, BuildRunManifest)

    @staticmethod
    def _record_matches_current(record: ArtifactRecord) -> bool:
        """Check that the artifact path still has the recorded content identity."""
        try:
            current = ArtifactRecord.from_path(Path(record.path))
        except (OSError, ValueError):
            return False
        return bool(
            current.sha256
            and current.sha256 == record.sha256
            and current.size_bytes == record.size_bytes
        )

    def _d1_cache_inputs_current(
        self,
        manifest: BuildRunManifest,
        verified_d1_records: list[ArtifactRecord],
    ) -> bool:
        """Match D1's actual runtime registry and three graph source inputs."""
        if manifest.stage_id != StageId.D1:
            return False
        d1_manifest_path = self.stage_manifest_path(StageId.D1).resolve()
        current_manifest = self._load_stage_manifest(StageId.D1)
        if current_manifest is None or current_manifest.model_dump(
            mode="json"
        ) != manifest.model_dump(mode="json"):
            return False
        manifest_records = [
            record
            for record in verified_d1_records
            if Path(record.path).resolve() == d1_manifest_path
        ]
        # The snapshot already reconciled the producer inputs, coverage and graph bytes.
        return len(manifest_records) == 1 and self._record_matches_current(manifest_records[0])

    @staticmethod
    def _manifest_has_errors(manifest: BuildRunManifest) -> bool:
        return bool(manifest.errors) or any(
            finding.severity.lower() == "error" for finding in manifest.findings
        )

    def _d1_snapshot_inputs(self, *, release: bool = False) -> list[ArtifactRecord]:
        """Recompute and content-verify the D1 gate before dependent stage use."""
        from polisyos.data_forge.domains.ukraine.builders.release import (
            _verified_d1_graph_inputs,
        )

        try:
            _, records, _ = _verified_d1_graph_inputs(self.config, release=release)
        except Exception as exc:
            raise StageBlockedError(
                "blocked_by_previous_stage",
                f"D1 evidence cannot be reused: {exc}",
            ) from exc
        return records

    def _d2_d5_cache_matches_d1(
        self,
        manifest: BuildRunManifest,
        current_d1_inputs: list[ArtifactRecord],
    ) -> bool:
        """Reuse only runs that recorded every exact verified D1 input identity."""
        if manifest.stage_id not in {StageId.D2, StageId.D5}:
            return False
        recorded_by_path: dict[Path, list[ArtifactRecord]] = {}
        for record in manifest.inputs:
            recorded_by_path.setdefault(Path(record.path).resolve(), []).append(record)
        for expected in current_d1_inputs:
            expected_path = Path(expected.path).resolve()
            matches = recorded_by_path.get(expected_path, [])
            if len(matches) != 1:
                return False
            recorded = matches[0]
            if (recorded.sha256, recorded.size_bytes) != (
                expected.sha256,
                expected.size_bytes,
            ):
                return False
        return bool(current_d1_inputs)

    def _merge_stage_inputs(
        self,
        materialized_inputs: list[ArtifactRecord],
        verified_d1_inputs: list[ArtifactRecord],
    ) -> list[ArtifactRecord]:
        """Keep both input sets and reject conflicting records for one path."""
        by_path: dict[Path, ArtifactRecord] = {}
        for record in (*materialized_inputs, *verified_d1_inputs):
            path = Path(record.path).resolve()
            existing = by_path.setdefault(path, record)
            if (existing.sha256, existing.size_bytes) != (record.sha256, record.size_bytes):
                raise StageBlockedError(
                    "blocked_by_previous_stage",
                    f"conflicting source input identities for {path}",
                )
        for record in by_path.values():
            if not self._record_matches_current(record):
                raise StageBlockedError(
                    "blocked_by_previous_stage",
                    f"source input changed before stage use: {record.path}",
                )
        return list(by_path.values())

    def _d1_stage_inputs(
        self,
        source_inputs: list[ArtifactRecord],
    ) -> list[ArtifactRecord]:
        """Bind D1's runtime registry and normalized sources to their live bytes."""
        registry_path = (
            self.config.build_root.runtime_dir
            / StageId.D0_P0.value
            / "agent_registry_runtime.parquet"
        )
        previous = self._load_stage_manifest(StageId.D0_P0)
        if (
            previous is None
            or previous.stage_id != StageId.D0_P0
            or previous.status != "completed"
            or self._manifest_has_errors(previous)
        ):
            raise StageBlockedError(
                "blocked_by_previous_stage",
                "D1 requires a completed, error-free D0 runtime registry.",
            )
        matches = [
            record
            for record in previous.outputs
            if Path(record.path).resolve() == registry_path.resolve()
        ]
        if len(matches) != 1:
            raise StageBlockedError(
                "blocked_by_previous_stage",
                "D1 requires one D0 runtime registry output record.",
            )
        return self._merge_stage_inputs(source_inputs, matches)

    def _manifest_outputs_current(
        self,
        manifest: BuildRunManifest,
        verified_records: list[ArtifactRecord] | None = None,
    ) -> bool:
        """Require outputs to match saved or already recomputed content records."""
        if not manifest.outputs:
            return False
        verified_by_path: dict[Path, list[ArtifactRecord]] = {}
        for record in verified_records or []:
            verified_by_path.setdefault(Path(record.path).resolve(), []).append(record)
        for output in manifest.outputs:
            path = Path(output.path).resolve()
            verified = verified_by_path.get(path, [])
            if verified:
                if len(verified) != 1 or (verified[0].sha256, verified[0].size_bytes) != (
                    output.sha256,
                    output.size_bytes,
                ):
                    return False
                continue
            if not self._record_matches_current(output):
                return False
        return True

    def _load_part_a_gate(self) -> PartAGateManifest | None:
        path = self.config.build_root.part_a_gate_manifest_path
        if not path.exists():
            return None
        return load_manifest(path, PartAGateManifest)

    def _ensure_part_a_gate(self) -> None:
        gate = self._load_part_a_gate()
        if gate is None:
            raise StageBlockedError(
                "blocked_by_part_a_gate",
                "Part B stage blocked because part_a_gate_manifest.json is missing.",
            )
        if not gate.passed:
            raise StageBlockedError(
                "blocked_by_part_a_gate",
                f"Part B stage blocked because Part A gate status is {gate.status}.",
            )

    def _ensure_previous_stage_manifests(self, stage_id: StageId) -> None:
        for previous in self.config.stages[stage_id.value].required_previous_stages:
            manifest = self._load_stage_manifest(previous)
            if (
                manifest is None
                or manifest.stage_id != previous
                or manifest.status != "completed"
                or self._manifest_has_errors(manifest)
            ):
                raise StageBlockedError(
                    "blocked_by_previous_stage",
                    f"Stage {stage_id.value} requires completed stage {previous.value}.",
                )

    def _write_run_manifest(self, path: Path, manifest: BuildRunManifest) -> BuildRunManifest:
        write_manifest(path, manifest)
        append_resource_usage(
            self.config.build_root.resource_usage_path,
            {
                "timestamp": utc_now_iso(),
                "stage_id": manifest.stage_id.value,
                "status": manifest.status,
                "elapsed_s": manifest.elapsed_s,
                "peak_rss_gib": manifest.peak_rss_gib,
                "disk_used_gib": manifest.disk_used_gib,
            },
        )
        stage_metrics_payload = {}
        stage_metrics_path = self.config.build_root.stage_metrics_path
        if stage_metrics_path.exists():
            stage_metrics_payload = json.loads(stage_metrics_path.read_text(encoding="utf-8"))
        stage_metrics_payload[manifest.stage_id.value] = manifest.metrics
        write_stage_metrics(stage_metrics_path, stage_metrics_payload)
        write_prometheus_metrics(
            self.config.build_root.metrics_prom_path,
            {
                f'ukraine_data_stage_elapsed_seconds{{stage="{manifest.stage_id.value}"}}': manifest.elapsed_s,
                f'ukraine_data_stage_peak_rss_gib{{stage="{manifest.stage_id.value}"}}': manifest.peak_rss_gib,
                f'ukraine_data_stage_disk_used_gib{{stage="{manifest.stage_id.value}"}}': manifest.disk_used_gib,
            },
        )
        return manifest

    def _run_stage_with_tracking(
        self,
        stage_id: StageId,
        *,
        inputs: list[ArtifactRecord],
        warnings: list[str] | None = None,
        resume_from: str | None = None,
    ) -> StageRunSummary:
        stage_path = self.stage_manifest_path(stage_id)
        started_at = utc_now_iso()
        tracker = ResourceTracker(self.config.build_root.root)
        errors: list[str] = []
        findings: list[ValidationFinding] = []
        warnings_list = list(warnings or [])
        outputs: list[ArtifactRecord] = []
        metrics: dict[str, Any] = {}
        status = "completed"
        start = time.perf_counter()
        try:
            builder = _builders.STAGE_BUILDERS[stage_id]
            self._log(f"building stage {stage_id.value}")
            result = builder(self.config)
            result.validate_inputs()
            for record in result.inputs:
                current = ArtifactRecord.from_path(Path(record.path))
                if current.sha256 != record.sha256 or current.size_bytes != record.size_bytes:
                    raise ValueError("stage builder input content does not match its record")
            builder_input_paths = [Path(item.path).resolve() for item in result.inputs]
            if len(builder_input_paths) != len(set(builder_input_paths)):
                raise ValueError("stage builder returned duplicate input paths")
            existing_input_paths = {Path(item.path).resolve() for item in inputs}
            if existing_input_paths.intersection(builder_input_paths):
                raise ValueError("stage builder inputs collide with orchestrator source inputs")
            inputs.extend(result.inputs)
            outputs = list(result.outputs.values())
            findings = list(result.findings)
            warnings_list.extend(result.warnings)
            metrics = dict(result.metrics)
            if any(finding.severity == "error" for finding in findings):
                status = "failed"
        except Exception as exc:
            status = "failed"
            errors.append(str(exc))
            if isinstance(exc, ObservationStagePartialError):
                metrics["partial_observation_stage"] = exc.partial_state
        elapsed_s = time.perf_counter() - start
        budget = self.config.stages[stage_id.value].resource_budget.time_budget_s
        if budget is not None and elapsed_s > budget:
            warnings_list.append(
                f"runtime_budget_exceeded: elapsed_s={elapsed_s:.3f} budget_s={budget:.3f}"
            )
            metrics["runtime_budget_exceeded"] = True
            metrics["runtime_budget_s"] = budget
            metrics["runtime_budget_ratio"] = elapsed_s / budget if budget else None
        peak_rss_gib = tracker.peak_rss_gib
        disk_used_gib = directory_size_gib(self.config.build_root.root)
        manifest = BuildRunManifest(
            run_id=_new_run_id(stage_id.value),
            stage_id=stage_id,
            status=status,
            started_at=started_at,
            finished_at=utc_now_iso(),
            elapsed_s=elapsed_s,
            peak_rss_gib=peak_rss_gib,
            disk_used_gib=disk_used_gib,
            inputs=inputs,
            outputs=outputs,
            warnings=warnings_list,
            errors=errors,
            findings=findings,
            resume_from=resume_from,
            metrics=metrics,
        )
        self._log(
            f"stage {stage_id.value} finished with status={status} elapsed_s={elapsed_s:.2f} "
            f"outputs={len(outputs)} findings={len(findings)} errors={len(errors)}"
        )
        return StageRunSummary(self._write_run_manifest(stage_path, manifest))

    def bootstrap_server(self, *, write_capabilities: bool = True) -> StageRunSummary:
        assert_server_execution_allowed(self.config.server)
        if self.bootstrap_script_renderer is None:
            raise OpsCompositionRequiredError(
                "Bootstrap commands require an Ops-owned renderer callback."
            )
        if write_capabilities and self.server_capability_probe is None:
            raise OpsCompositionRequiredError(
                "Server capability probes require an Ops-owned callback."
            )
        self.ensure_layout()
        tracker = ResourceTracker(self.config.build_root.root)
        started_at = utc_now_iso()
        env_path = self._write_server_env_file()
        bootstrap_script = self.write_bootstrap_script()
        outputs = [
            ArtifactRecord.from_path(env_path),
            ArtifactRecord.from_path(bootstrap_script),
        ]
        if write_capabilities:
            capability_path = self.write_server_capability_manifest()
            outputs.append(ArtifactRecord.from_path(capability_path))
        manifest = BuildRunManifest(
            run_id=_new_run_id(StageId.BOOTSTRAP_SERVER.value),
            stage_id=StageId.BOOTSTRAP_SERVER,
            status="completed",
            started_at=started_at,
            finished_at=utc_now_iso(),
            elapsed_s=0.0,
            peak_rss_gib=tracker.peak_rss_gib,
            disk_used_gib=directory_size_gib(self.config.build_root.root),
            inputs=[],
            outputs=outputs,
            warnings=[],
            errors=[],
            findings=[],
            metrics={"write_capabilities": write_capabilities},
        )
        return StageRunSummary(
            self._write_run_manifest(self.stage_manifest_path(StageId.BOOTSTRAP_SERVER), manifest)
        )

    def validate_part_a(self) -> StageRunSummary:
        started_at = utc_now_iso()
        # The shared gate first distinguishes an unavailable repository from a
        # server action. It still enforces server admission before invoking the
        # Ops runner for every usable checkout.
        gate = run_part_a_gate(
            self.config.server,
            self.workspace_root,
            runner=self.part_a_gate_runner,
        )
        self.ensure_layout()
        tracker = ResourceTracker(self.config.build_root.root)
        gate_path = write_manifest(self.config.build_root.part_a_gate_manifest_path, gate)
        manifest = BuildRunManifest(
            run_id=_new_run_id(StageId.VALIDATE_PART_A.value),
            stage_id=StageId.VALIDATE_PART_A,
            status=gate.status,
            started_at=started_at,
            finished_at=utc_now_iso(),
            elapsed_s=0.0,
            peak_rss_gib=tracker.peak_rss_gib,
            disk_used_gib=directory_size_gib(self.config.build_root.root),
            inputs=[],
            outputs=[ArtifactRecord.from_path(gate_path)],
            warnings=[],
            errors=[] if gate.passed else [f"part_a_gate_status={gate.status}"],
            findings=[],
            metrics={"passed": gate.passed, "skipped": gate.skipped, "notes": gate.notes},
        )
        return StageRunSummary(
            self._write_run_manifest(self.stage_manifest_path(StageId.VALIDATE_PART_A), manifest)
        )

    def build_stage(self, stage_id: StageId, *, resume: bool = False) -> StageRunSummary:
        if stage_id not in _builders.STAGE_BUILDERS:
            raise ValueError(f"unsupported build stage: {stage_id.value}")
        assert_server_execution_allowed(self.config.server)
        self.ensure_layout()
        existing = self._load_stage_manifest(stage_id)
        try:
            self._ensure_part_a_gate()
            self._ensure_previous_stage_manifests(stage_id)
            current_d1_inputs: list[ArtifactRecord] | None = None
            if stage_id == StageId.D2:
                current_d1_inputs = self._d1_snapshot_inputs()
            elif stage_id == StageId.D1 and resume and existing is not None:
                try:
                    current_d1_inputs = self._d1_snapshot_inputs()
                except StageBlockedError:
                    # A stale D1 cache is rebuilt; it does not block its own producer.
                    current_d1_inputs = None

            cache_candidate = (
                resume
                and existing is not None
                and existing.stage_id == stage_id
                and existing.status == "completed"
                and not self._manifest_has_errors(existing)
                and (stage_id != StageId.D1 or current_d1_inputs is not None)
                and self._manifest_outputs_current(
                    existing,
                    current_d1_inputs if stage_id == StageId.D1 else None,
                )
            )
            if cache_candidate:
                reusable = True
                if stage_id == StageId.D1:
                    reusable = current_d1_inputs is not None and self._d1_cache_inputs_current(
                        existing,
                        current_d1_inputs,
                    )
                elif stage_id == StageId.D2:
                    reusable = current_d1_inputs is not None and self._d2_d5_cache_matches_d1(
                        existing, current_d1_inputs
                    )
                elif stage_id == StageId.D5:
                    current_d1_inputs = self._d1_snapshot_inputs(release=True)
                    reusable = self._d2_d5_cache_matches_d1(existing, current_d1_inputs)
                if reusable:
                    return StageRunSummary(existing)

            inputs, source_warnings = self._materialize_source_inputs(stage_id)
            if stage_id == StageId.D1:
                inputs = self._d1_stage_inputs(inputs)
            elif stage_id == StageId.D2:
                if current_d1_inputs is None:
                    current_d1_inputs = self._d1_snapshot_inputs()
                inputs = self._merge_stage_inputs(inputs, current_d1_inputs)
            return self._run_stage_with_tracking(
                stage_id,
                inputs=inputs,
                warnings=source_warnings,
                resume_from=existing.run_id if existing is not None else None,
            )
        except StageBlockedError as exc:
            manifest = BuildRunManifest(
                run_id=_new_run_id(stage_id.value),
                stage_id=stage_id,
                status=exc.status,
                started_at=utc_now_iso(),
                finished_at=utc_now_iso(),
                elapsed_s=0.0,
                peak_rss_gib=0.0,
                disk_used_gib=directory_size_gib(self.config.build_root.root),
                inputs=[],
                outputs=[],
                warnings=[],
                errors=[str(exc)],
                findings=[],
                resume_from=existing.run_id if existing is not None else None,
                metrics={},
            )
            return StageRunSummary(
                self._write_run_manifest(self.stage_manifest_path(stage_id), manifest)
            )

    def build_full(self, *, resume: bool = False) -> list[StageRunSummary]:
        summaries: list[StageRunSummary] = []
        for stage_id in (StageId.D0_P0, StageId.D1, StageId.D2, StageId.D3, StageId.D4, StageId.D5):
            summary = self.build_stage(stage_id, resume=resume)
            summaries.append(summary)
            if summary.status != "completed":
                break
        return summaries

    def release(self, *, resume: bool = False) -> StageRunSummary:
        return self.build_stage(StageId.D5, resume=resume)

    def validate_stage_outputs(self, stage_id: StageId) -> StageRunSummary:
        manifest = self._load_stage_manifest(stage_id)
        if manifest is None:
            raise FileNotFoundError(f"missing build run manifest for stage {stage_id.value}")
        findings: list[ValidationFinding] = []
        for output in manifest.outputs:
            if not Path(output.path).exists():
                findings.append(
                    _make_validation_finding(
                        severity="error",
                        code="missing_output",
                        message=f"expected output missing: {output.path}",
                    )
                )
        validation_manifest = BuildRunManifest(
            run_id=_new_run_id(f"validate_{stage_id.value}"),
            stage_id=stage_id,
            status="completed" if not findings else "failed",
            started_at=utc_now_iso(),
            finished_at=utc_now_iso(),
            elapsed_s=0.0,
            peak_rss_gib=0.0,
            disk_used_gib=directory_size_gib(self.config.build_root.root),
            inputs=manifest.outputs,
            outputs=[],
            warnings=[],
            errors=[],
            findings=findings,
            metrics={"validated_stage": stage_id.value},
        )
        path = self.config.build_root.manifests_dir / f"validate_{stage_id.value}.json"
        return StageRunSummary(self._write_run_manifest(path, validation_manifest))


__all__ = [
    "StageBlockedError",
    "StageRunSummary",
    "UkraineDataOrchestrator",
    "load_pipeline_config",
]
