"""Resolve artifact and value provenance into runtime lineage response DTOs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import ArtifactRef, artifact_ref_for_manifest, read_core_json_artifact
from polisyos.core.artifacts.graph import NodeStatus, resolve_dependency_graph
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import artifact_ref_identity_key
from polisyos.core.canon import content_hash
from polisyos.core.contracts.runtime import (
    ArtifactLineageEdge,
    ArtifactLineageNode,
    ArtifactLineageView,
    LineageCompactSummaryItem,
    LineageExportLinks,
    LineageGraphEdge,
    LineageGraphNode,
    LineageGraphView,
    LineageRef,
    LineageSummaryKind,
    QuantityCoverageEntry,
    QuantityCoverageSummary,
    QuantityValue,
    TemporalRef,
    TemporalScope,
    UnitRef,
)
from polisyos.fabric.connectors.contracts import SourceContract, load_source_contracts
from polisyos.fabric.evidence.decision_data import (
    FabricDecisionData,
    FabricDecisionDataCoverage,
    QualityRef,
    SourceContractRef,
    access_ref_from_source_field_policy,
    coverage_from_decision_data,
    from_runtime_quantities,
)
from polisyos.runtime.http.services.migration_inspection import (
    MigrationInspectionRefusedError,
    inspect_selected_migration,
    migration_surface,
)
from polisyos.runtime.http.services.temporal import TemporalService
from polisyos.runtime.quality.authority import (
    AuthoritySurfaceDecision,
    authority_surface_decision,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts.protocol import ArtifactStore
    from polisyos.fabric.provenance.lineage import LineageTrace
    from polisyos.runtime.http.services.run_index import IndexedRunRecord, RunIndexService

DEFAULT_DECISION_SOURCE_CONTRACT = SourceContractRef(
    id="worldbank.wdi.generic",
    version="1.1.0",
)
_SOURCE_CONTRACT_SNAPSHOT = (
    Path(__file__).resolve().parents[5]
    / "schemas"
    / "snapshots"
    / "fabric"
    / "source_contracts_v2.json"
)
_SOURCE_CONTRACT_CACHE: dict[str, SourceContract] | None = None


def read_snapshot_collection_origin(
    store: ArtifactStore,
    snapshot_ref: ArtifactRef,
    *,
    tenant_id: str | None,
    cell_id: str | None,
) -> ArtifactRef | None:
    """Resolve a selected origin within the same runtime read guard as the request."""
    from polisyos.runtime.http.resilience import (
        GuardedDependencyProxy,
        _require_runtime_filesystem_guard,
        run_guarded_dependency_operation,
    )
    from polisyos.runtime.quality.data_snapshot_lineage import selected_snapshot_source_collection

    def read_origin() -> ArtifactRef | None:
        reader = (
            _require_runtime_filesystem_guard(store).backend
            if isinstance(store, GuardedDependencyProxy)
            else store
        )
        return selected_snapshot_source_collection(
            reader, snapshot_ref, tenant_id=tenant_id, cell_id=cell_id
        )

    try:
        return run_guarded_dependency_operation(store, read_origin)
    except (OSError, RuntimeError, ValueError):
        return None


class LineageSurfaceAdmissionError(RuntimeError):
    """Raised when the composed authority gate blocks a lineage read."""

    def __init__(self, decision: AuthoritySurfaceDecision) -> None:
        self.decision = decision
        super().__init__(
            f"lineage surface admission blocked for {decision.surface}: {decision.reason}"
        )


class LineageService:
    """Build bounded upstream dependency graphs from CAS manifests.

    Traversal is capped by `default_max_depth` and `default_max_nodes` to keep
    API responses predictable. Missing or corrupted dependencies are surfaced in
    the returned `ArtifactLineageView` rather than raised as hard failures.
    """

    def __init__(
        self,
        *,
        store: ArtifactStore,
        run_index: RunIndexService | None = None,
        default_max_depth: int = 64,
        default_max_nodes: int = 2000,
        default_timeout_seconds: float = 1.5,
        traversal_batch_size: int = 128,
    ) -> None:
        self._store = store
        self._run_index = run_index
        self._default_max_depth = max(default_max_depth, 1)
        self._default_max_nodes = max(default_max_nodes, 1)
        self._default_timeout_seconds = max(default_timeout_seconds, 0.01)
        self._traversal_batch_size = max(traversal_batch_size, 1)

    def build_for_artifact_ids(
        self,
        artifact_ids: list[ArtifactID | ArtifactRef],
        *,
        max_depth: int | None = None,
        max_nodes: int | None = None,
        timeout_seconds: float | None = None,
        enforce_missing_authority: bool = False,
        migration_audit_ref: ArtifactRef | None = None,
    ) -> ArtifactLineageView:
        """Return a merged lineage graph for one or more root artifacts."""
        if migration_audit_ref is not None and (
            artifact_ids != [migration_audit_ref]
            or migration_audit_ref.manifest_profile_sha256 is None
        ):
            raise MigrationInspectionRefusedError("selected_migration_lineage_required")
        if not artifact_ids:
            return ArtifactLineageView(root_artifact_ids=[])

        root_ids = [
            root.artifact_id if isinstance(root, ArtifactRef) else root for root in artifact_ids
        ]
        for root in artifact_ids:
            self._assert_surface_admission_allowed(
                root,
                surface="lineage",
                enforce_missing_authority=enforce_missing_authority,
            )

        depth_limit = max_depth if max_depth is not None else self._default_max_depth
        node_limit = max_nodes if max_nodes is not None else self._default_max_nodes
        timeout_budget = (
            max(float(timeout_seconds), 0.01)
            if timeout_seconds is not None
            else self._default_timeout_seconds
        )

        node_map: dict[tuple[str, str | None], ArtifactLineageNode] = {}
        edge_map: dict[tuple[str, str | None, str, str | None, str], ArtifactLineageEdge] = {}
        missing_ids: set[str] = set()
        corrupted_ids: set[str] = set()
        is_complete = True
        root_refs: list[ArtifactRef] = []
        profile_limitations: list[str] = []

        for root in artifact_ids:
            preserve_profiles = isinstance(root, ArtifactRef)
            graph = resolve_dependency_graph(
                self._store,
                root,
                max_depth=depth_limit,
                max_nodes=node_limit,
                verify_integrity=True,
                timeout_seconds=timeout_budget,
                batch_size=self._traversal_batch_size,
                preserve_manifest_profiles=preserve_profiles,
            )
            # Check the actual manifest resolved by the graph. Even callers
            # that permit incomplete ordinary lineage cannot turn a migration
            # root into a current decision, impact or export.
            for resolved in graph.nodes.values():
                if resolved.depth != 0 or resolved.manifest is None:
                    continue
                if migration_surface(resolved.manifest):
                    if (
                        migration_audit_ref is None
                        or artifact_ref_for_manifest(resolved.manifest) != migration_audit_ref
                    ):
                        raise MigrationInspectionRefusedError("selected_migration_lineage_required")
                    inspect_selected_migration(self._store, resolved.manifest)
                elif migration_audit_ref is not None:
                    raise MigrationInspectionRefusedError("migration_lineage_root_mismatch")
            if migration_audit_ref is not None and (
                not graph.is_complete
                or graph.timed_out
                or not any(
                    node.depth == 0 and node.manifest is not None and node.is_present
                    for node in graph.nodes.values()
                )
            ):
                raise MigrationInspectionRefusedError("incomplete_migration_lineage")
            if isinstance(root, ArtifactRef):
                root_refs.append(root)
                if root.manifest_profile_sha256 is None:
                    profile_limitations.append("root_manifest_profile_not_established")
            else:
                profile_limitations.append("root_manifest_profile_not_established")
            if graph.timed_out or not graph.is_complete:
                is_complete = False

            for node in graph.nodes.values():
                artifact_id = str(node.artifact_id)
                status = node.status.value
                identity = (artifact_id, node.manifest_profile_sha256)
                existing = node_map.get(identity)
                candidate = ArtifactLineageNode(
                    artifact_id=artifact_id,
                    manifest_profile_sha256=node.manifest_profile_sha256,
                    role=node.role,
                    kind=node.kind,
                    media_type=node.media_type,
                    status=status,
                    byte_size=max(int(node.byte_size), 0),
                    depth=max(int(node.depth), 0),
                )
                if existing is None:
                    node_map[identity] = candidate
                else:
                    node_map[identity] = _merge_nodes(existing, candidate)

                if node.status == NodeStatus.CORRUPTED:
                    corrupted_ids.add(artifact_id)
                    is_complete = False
                elif node.status != NodeStatus.PRESENT:
                    missing_ids.add(artifact_id)
                    is_complete = False

            for edge in graph.edges:
                key = (
                    str(edge.parent_id),
                    edge.parent_manifest_profile_sha256,
                    str(edge.child_id),
                    edge.child_manifest_profile_sha256,
                    edge.role,
                )
                if key not in edge_map:
                    edge_map[key] = ArtifactLineageEdge(
                        parent_artifact_id=key[0],
                        parent_manifest_profile_sha256=key[1],
                        child_artifact_id=key[2],
                        child_manifest_profile_sha256=key[3],
                        role=key[4],
                    )

        nodes = sorted(
            node_map.values(),
            key=lambda item: (
                item.depth,
                item.artifact_id,
                item.manifest_profile_sha256 or "",
            ),
        )
        edges = sorted(
            edge_map.values(),
            key=lambda item: (
                item.parent_artifact_id,
                item.parent_manifest_profile_sha256 or "",
                item.child_artifact_id,
                item.child_manifest_profile_sha256 or "",
                item.role,
            ),
        )
        total_size = sum(node.byte_size for node in nodes)

        return ArtifactLineageView(
            root_artifact_ids=[str(item) for item in root_ids],
            root_artifact_refs=root_refs,
            total_nodes=len(nodes),
            total_edges=len(edges),
            total_size_bytes=total_size,
            is_complete=is_complete and not profile_limitations,
            notes=sorted(set(profile_limitations)),
            missing_artifact_ids=sorted(missing_ids),
            corrupted_artifact_ids=sorted(corrupted_ids),
            nodes=nodes,
            edges=edges,
        )

    def build_runtime_lineage(
        self,
        lineage_id: str,
        *,
        enforce_missing_authority: bool = False,
    ) -> LineageGraphView:
        """Return a compact + full runtime lineage graph for one lineage id."""
        artifact_id = _parse_artifact_lineage_id(lineage_id)
        if artifact_id is not None and self._store.has(artifact_id):
            artifact_view = self.build_for_artifact_ids(
                [artifact_id],
                enforce_missing_authority=enforce_missing_authority,
            )
            return _artifact_lineage_to_runtime_view(
                lineage_id=lineage_id,
                artifact_view=artifact_view,
            )

        return _untraced_lineage_view(
            lineage_id=lineage_id,
            reason_code="lineage_id_not_resolved",
            tracking_issue="policyos://quantity-coverage/unresolved-lineage",
        )

    def build_runtime_lineage_batch(
        self,
        lineage_ids: list[str],
        *,
        selected_artifact_refs: list[ArtifactRef | None] | None = None,
        run_id: str | None = None,
        enforce_missing_authority: bool = False,
    ) -> list[LineageGraphView]:
        """Return request-ordered graphs with reader-derived per-entry run binding.

        ``run_id`` is candidate context only. A source-run relation is emitted
        only when this service resolves the run and the canonical selected
        decision-packet ref exactly matches the entry's complete CAS profile.
        """
        if selected_artifact_refs is not None and len(selected_artifact_refs) != len(lineage_ids):
            raise ValueError("selected_artifact_refs must align with lineage_ids")
        if run_id is not None and selected_artifact_refs is None:
            raise ValueError("run_id requires aligned selected_artifact_refs")

        run_selection: tuple[ArtifactRef, str] | None = None
        resolved_run_id: str | None = None
        if run_id is not None and self._run_index is not None:
            try:
                run = self._run_index.get_run(run_id)
            except KeyError:
                run = None
            if run is not None:
                run_selection = self.selected_decision_packet_ref_for_run(run)
                if run_selection is not None:
                    resolved_run_id = run.run_id

        keys: list[tuple[Any, ...]] = []
        resolved: dict[tuple[Any, ...], LineageGraphView] = {}
        for index, lineage_id in enumerate(lineage_ids):
            selected_ref = (
                selected_artifact_refs[index] if selected_artifact_refs is not None else None
            )
            if selected_ref is not None:
                expected_id = f"artifact:{selected_ref.artifact_id}"
                if lineage_id != expected_id:
                    raise ValueError("selected artifact profile does not match lineage id")
                self.verify_selected_artifact_ref(selected_ref)

            run_relation: tuple[str, str] | None = None
            if (
                selected_ref is not None
                and run_selection is not None
                and resolved_run_id is not None
                and artifact_ref_identity_key(selected_ref)
                == artifact_ref_identity_key(run_selection[0])
            ):
                run_relation = (resolved_run_id, run_selection[1])

            profile_verified = selected_ref is not None and (
                run_id is None or run_relation is not None
            )
            provenance = (
                run_relation[1]
                if run_relation is not None
                else ("reader_materialized" if profile_verified else None)
            )
            source_run_id = run_relation[0] if run_relation is not None else None
            binding_status = (
                "verified"
                if profile_verified
                else (
                    "not_established"
                    if selected_artifact_refs is not None or run_id is not None
                    else None
                )
            )
            ref_identity = (
                artifact_ref_identity_key(selected_ref) if selected_ref is not None else None
            )
            key = (lineage_id, ref_identity, provenance, source_run_id, binding_status)
            keys.append(key)
            if key in resolved:
                continue

            if selected_ref is None:
                lineage = self.build_runtime_lineage(
                    lineage_id,
                    enforce_missing_authority=enforce_missing_authority,
                ).model_copy(
                    update={
                        "profile_binding_status": binding_status,
                        "selected_artifact_ref": None,
                        "artifact_ref_provenance": None,
                        "source_run_id": None,
                        "trust_metadata": None,
                    }
                )
            else:
                artifact_view = self.build_for_artifact_ids(
                    [selected_ref],
                    enforce_missing_authority=enforce_missing_authority,
                )
                lineage = _artifact_lineage_to_runtime_view(
                    lineage_id=lineage_id,
                    artifact_view=artifact_view,
                ).model_copy(
                    update={
                        "selected_artifact_ref": selected_ref,
                        "profile_binding_status": binding_status,
                        "artifact_ref_provenance": provenance,
                        "source_run_id": source_run_id,
                        "trust_metadata": None,
                    }
                )
            resolved[key] = lineage
        return [resolved[key] for key in keys]

    def selected_decision_packet_ref_for_run(
        self,
        run: IndexedRunRecord,
    ) -> tuple[ArtifactRef, Literal["run_output_ref", "reader_materialized"]] | None:
        """Resolve the selected decision-packet profile from its verified bytes."""
        run_ref = run.decision_packet_ref
        if run_ref is None:
            return None
        profiled = read_core_json_artifact(self._store, run_ref)
        selected_profile = profiled.selected_manifest_profile_sha256
        if selected_profile is None:
            return None
        selected_ref = run_ref.model_copy(update={"manifest_profile_sha256": selected_profile})
        provenance: Literal["run_output_ref", "reader_materialized"] = (
            "run_output_ref"
            if run_ref.manifest_profile_sha256 == selected_profile
            else "reader_materialized"
        )
        return selected_ref, provenance

    def verify_selected_artifact_ref(self, ref: ArtifactRef) -> ArtifactRef:
        """Resolve an exact selected JSON profile and verify its bytes in CAS."""
        if ref.manifest_profile_sha256 is None:
            raise ValueError("selected artifact reference must name a manifest profile")
        profiled = read_core_json_artifact(self._store, ref)
        if profiled.selected_manifest_profile_sha256 != ref.manifest_profile_sha256:
            raise ValueError("selected artifact profile differs from the reader resolution")
        return ref

    def build_from_fabric_trace(
        self,
        trace: LineageTrace,
        *,
        lineage_id: str | None = None,
    ) -> LineageGraphView:
        """Project a Fabric `LineageTrace` into the runtime lineage graph contract.

        Runtime HTTP lookups resolve persisted artifact lineage today. This
        adapter is the in-process bridge for Fabric value lineage callers that
        already hold a `trace_value_origin()` / `trace_claim_origin()` result.
        """
        resolved_id = lineage_id or f"fabric:{trace.root_id}"
        nodes = [
            LineageGraphNode(
                id=str(node.node_id),
                kind=str(node.kind or "unknown"),
                label=str(node.label or node.node_id),
                metadata=dict(getattr(node, "attributes", {}) or {}),
            )
            for node in getattr(trace, "nodes", ())
        ]
        edges = [
            LineageGraphEdge(
                source_id=str(source_id),
                target_id=str(target_id),
                relation=str(relation),
            )
            for source_id, target_id, relation in getattr(trace, "edges", ())
        ]
        payload_for_hash = {
            "lineage_id": resolved_id,
            "nodes": [node.model_dump(mode="json") for node in nodes],
            "edges": [edge.model_dump(mode="json") for edge in edges],
        }
        return LineageGraphView(
            id=resolved_id,
            status="verified" if nodes else "untraced",
            hash=content_hash(json.dumps(payload_for_hash, sort_keys=True), prefix=True),
            freshness="current" if nodes else "unknown",
            compact_summary=_compact_summary_from_runtime_nodes(nodes, root_id=trace.root_id),
            nodes=nodes,
            edges=edges,
            exports=_export_links(resolved_id),
            metadata={
                "source": "fabric.lineage_trace",
                "root_id": str(trace.root_id),
                "total_nodes": len(nodes),
                "total_edges": len(edges),
            },
        )

    def export_runtime_lineage(self, lineage_id: str, *, format_name: str) -> dict[str, Any]:
        """Return a best-effort external lineage representation for one runtime lineage id."""
        graph = self.build_runtime_lineage(lineage_id, enforce_missing_authority=True)
        if format_name == "openlineage":
            inputs = [
                {"namespace": "polisyos.lineage", "name": node.id}
                for node in graph.nodes
                if node.id != graph.id
            ]
            outputs = [{"namespace": "polisyos.lineage", "name": graph.id}]
            return {
                "eventType": "COMPLETE",
                "producer": "polisyos-runtime-api",
                "run": {"runId": graph.id},
                "job": {"namespace": "polisyos.runtime.lineage", "name": graph.id},
                "inputs": inputs,
                "outputs": outputs,
                "facets": {
                    "polisyos_status": {
                        "_producer": "polisyos-runtime-api",
                        "_schemaURL": "https://polisyos.dev/schemas/lineage-status",
                        "status": graph.status,
                        "freshness": graph.freshness,
                        "hash": graph.hash,
                    }
                },
            }
        if format_name == "prov":
            return {
                "prefix": {"polisyos": "https://polisyos.dev/prov/"},
                "entity": {
                    node.id: {
                        "prov:label": node.label,
                        "polisyos:kind": node.kind,
                        **node.metadata,
                    }
                    for node in graph.nodes
                },
                "wasDerivedFrom": [
                    {
                        "generatedEntity": edge.target_id,
                        "usedEntity": edge.source_id,
                        "polisyos:relation": edge.relation,
                    }
                    for edge in graph.edges
                ],
            }
        raise ValueError(f"Unsupported lineage export format: {format_name}")

    def build_quantity_inventory_for_run(
        self,
        run: IndexedRunRecord,
    ) -> tuple[list[QuantityValue], QuantityCoverageSummary, list[QuantityCoverageEntry]]:
        """Build a class-aware quantity inventory for one indexed run."""
        quantities: list[QuantityValue] = []
        entries: list[QuantityCoverageEntry] = []
        decision_packet_ref = run.decision_packet_ref

        if decision_packet_ref is not None:
            selected_packet = self.selected_decision_packet_ref_for_run(run)
            if selected_packet is None:
                raise ValueError("decision packet has no selected manifest profile")
            selected_ref, artifact_ref_provenance = selected_packet
            artifact_id = ArtifactID.model_validate(str(selected_ref.artifact_id))
            profiled = read_core_json_artifact(self._store, selected_ref)
            if isinstance(profiled.value, dict):
                quantities.extend(
                    _decision_packet_quantities(
                        profiled.value,
                        artifact_id=str(artifact_id),
                        selected_artifact_ref=selected_ref,
                        artifact_ref_provenance=artifact_ref_provenance,
                        source_run_id=str(run.run_id),
                        canon_read_status=profiled.status,
                    )
                )

        telemetry_lineage = _untraced_ref(
            reason_code="runtime_telemetry_not_decision_bearing",
            tracking_issue="policyos://quantity-coverage/runtime-telemetry",
            lineage_id=f"run:{run.run_id}:telemetry",
        )
        if run.details.duration_ms is not None:
            quantities.append(
                QuantityValue(
                    point=float(run.details.duration_ms),
                    unit=UnitRef(code="ms", system="ucum", display="ms"),
                    metric_id="duration_ms",
                    label="Run duration",
                    lineage=telemetry_lineage,
                    time=_temporal_ref(run.details.started_at, run.details.finished_at),
                    quantity_class="telemetry",
                )
            )
        quantities.append(
            QuantityValue(
                point=float(run.summary.root_artifact_count),
                unit=UnitRef(code="1", system="ucum", display="count"),
                metric_id="root_artifact_count",
                label="Root artifact count",
                lineage=telemetry_lineage,
                time=_temporal_ref(run.details.started_at, run.details.finished_at),
                quantity_class="telemetry",
            )
        )

        for quantity in quantities:
            entries.append(_coverage_entry(quantity))

        return quantities, _coverage_summary(entries), entries

    def build_fabric_decision_data_for_run(
        self,
        run: IndexedRunRecord,
        *,
        temporal_scope: TemporalScope | None = None,
    ) -> tuple[list[FabricDecisionData], FabricDecisionDataCoverage]:
        """Build Fabric trust envelopes for decision quantities in one run."""
        quantities, coverage, entries = self.build_quantity_inventory_for_run(run)
        if temporal_scope is not None:
            quantities, coverage, _entries = TemporalService.project_quantities(
                quantities, entries, temporal_scope
            )
        return self.build_fabric_decision_data_for_quantities(
            quantities,
            coverage,
            temporal_scope=temporal_scope,
            source_contract=self.source_contract_ref_for_run(run),
        )

    def build_fabric_decision_data_for_quantities(
        self,
        quantities: list[QuantityValue],
        coverage: QuantityCoverageSummary,
        *,
        temporal_scope: TemporalScope | None = None,
        source_contract: SourceContractRef | None = None,
    ) -> tuple[list[FabricDecisionData], FabricDecisionDataCoverage]:
        """Project Runtime QuantityValue rows into Fabric trust envelopes."""
        resolved_source_contract = source_contract or DEFAULT_DECISION_SOURCE_CONTRACT
        source_contract_model = _source_contract_model_from_ref(resolved_source_contract)
        decision_data = from_runtime_quantities(
            quantities,
            source_contract=resolved_source_contract,
            temporal_scope=temporal_scope,
            access_resolver=(
                lambda quantity, _index: (
                    access_ref_from_source_field_policy(
                        source_contract_model,
                        field_id=str(getattr(quantity, "metric_id", "") or "*"),
                    )
                    if source_contract_model is not None
                    else None
                )
            ),
        )
        return (
            decision_data,
            coverage_from_decision_data(
                decision_data,
                telemetry=coverage.telemetry,
                layout=coverage.layout,
                debug=coverage.debug,
            ),
        )

    def source_contract_ref_for_run(self, run: IndexedRunRecord) -> SourceContractRef:
        """Resolve the SourceContract v2 reference used by a run's decision data."""
        if run.decision_packet_ref is None:
            return DEFAULT_DECISION_SOURCE_CONTRACT
        try:
            profiled = read_core_json_artifact(self._store, run.decision_packet_ref)
        except CanonicalProfileRefusalError:
            raise
        except TypeError, ValueError:
            return DEFAULT_DECISION_SOURCE_CONTRACT
        if isinstance(profiled.value, Mapping):
            resolved = _source_contract_from_payload(profiled.value)
            if resolved is not None:
                return resolved
        return DEFAULT_DECISION_SOURCE_CONTRACT

    def build_quality_refs_batch(
        self,
        decision_data: list[FabricDecisionData],
    ) -> dict[str, QualityRef]:
        """Return quality refs for a decision-data batch without per-ref lookups."""
        return {item.id: item.quality for item in decision_data}

    def build_trust_refs_batch(
        self,
        decision_data: list[FabricDecisionData],
    ) -> dict[str, dict[str, Any]]:
        """Return trust-envelope refs for a decision-data batch without N+1 fetches."""
        return {
            item.id: {
                "quality": item.quality.model_dump(mode="json"),
                "access": item.access.model_dump(mode="json"),
                "lineage": item.lineage.model_dump(mode="json"),
                "replay": item.replay.model_dump(mode="json"),
                "time": item.time.model_dump(mode="json"),
                "gaps": [gap.model_dump(mode="json") for gap in item.gaps],
            }
            for item in decision_data
        }

    def benchmark_compact_lineage_batch(self, lineage_ids: list[str]) -> dict[str, Any]:
        """Measure local compact lineage batch lookup latency for acceptance tests."""
        started = perf_counter()
        lineages = self.build_runtime_lineage_batch(lineage_ids)
        elapsed_ms = (perf_counter() - started) * 1000.0
        return {
            "count": len(lineage_ids),
            "unique_count": len(set(lineage_ids)),
            "p95_ms": elapsed_ms,
            "status_counts": {
                status: sum(lineage.status == status for lineage in lineages)
                for status in sorted({lineage.status for lineage in lineages})
            },
        }

    def benchmark_full_lineage_graph(
        self,
        artifact_ids: Sequence[str | ArtifactRef],
    ) -> dict[str, Any]:
        """Measure full graph lookup while preserving supplied root profiles."""
        roots: list[ArtifactID | ArtifactRef] = [
            artifact_id
            if isinstance(artifact_id, ArtifactRef)
            else ArtifactID.model_validate(artifact_id)
            for artifact_id in artifact_ids
        ]
        started = perf_counter()
        graph = self.build_for_artifact_ids(roots)
        elapsed_ms = (perf_counter() - started) * 1000.0
        return {
            "root_count": len(roots),
            "node_count": graph.total_nodes,
            "edge_count": graph.total_edges,
            "p95_ms": elapsed_ms,
            "is_complete": graph.is_complete,
        }

    def assert_run_decision_surface_allowed(
        self,
        run: IndexedRunRecord,
        *,
        surface: str,
    ) -> None:
        """Gate a run's decision-packet artifact before surfacing derived quantities.

        Applied at the user-facing quantity / fabric-decision egress, not inside the
        shared inventory builder which internal flows (reissue, feedback, compare,
        scenarios) reuse without surfacing payload to a caller.
        """

        if run.decision_packet_ref is None:
            return
        artifact_id = ArtifactID.model_validate(str(run.decision_packet_ref.artifact_id))
        self._assert_surface_admission_allowed(
            artifact_id, surface=surface, enforce_missing_authority=True
        )

    def _assert_surface_admission_allowed(
        self,
        artifact_id: ArtifactID | ArtifactRef,
        *,
        surface: str,
        enforce_missing_authority: bool = False,
    ) -> None:
        # User-facing surfaces pass ``enforce_missing_authority=True`` so a
        # clean no-authority artifact is blocked (fail closed). Internal flows
        # (reissue/feedback/compare/scenarios) reuse the lenient default.
        selected_ref = artifact_id if isinstance(artifact_id, ArtifactRef) else None
        selected_id = selected_ref.artifact_id if selected_ref is not None else artifact_id
        decision = authority_surface_decision(
            {"lineage_root_artifact_id": str(selected_id)},
            surface=surface,
            artifact_ref_or_route=f"lineage://{selected_id}",
            # This is a fixed secret-scan scope label, not a credential.
            secret_pii_scope="dashboard/public/export packets",  # noqa: S106
            block_on_secret_findings=True,
            artifact_store=self._store,
            artifact_id=selected_id,
            artifact_ref=selected_ref,
            require_cas_integrity=True,
            missing_authority_disposition="block" if enforce_missing_authority else "downgrade",
        )
        if decision.blocking or (
            decision.visible_downgrade and decision.reason != "authority_surface_signal_missing"
        ):
            raise LineageSurfaceAdmissionError(decision)


def _merge_nodes(lhs: ArtifactLineageNode, rhs: ArtifactLineageNode) -> ArtifactLineageNode:
    best_status = lhs.status
    if lhs.status != "present" and rhs.status == "present":
        best_status = rhs.status
    elif lhs.status != "present" and rhs.status != "present":
        best_status = min(lhs.status, rhs.status)

    return ArtifactLineageNode(
        artifact_id=lhs.artifact_id,
        manifest_profile_sha256=lhs.manifest_profile_sha256,
        role=lhs.role or rhs.role,
        kind=lhs.kind or rhs.kind,
        media_type=lhs.media_type or rhs.media_type,
        status=best_status,
        byte_size=max(lhs.byte_size, rhs.byte_size),
        depth=min(lhs.depth, rhs.depth),
    )


def _parse_artifact_lineage_id(lineage_id: str) -> ArtifactID | None:
    candidate = lineage_id.removeprefix("artifact:")
    try:
        return ArtifactID.model_validate(candidate)
    except TypeError, ValueError:
        return None


def _artifact_lineage_to_runtime_view(
    *,
    lineage_id: str,
    artifact_view: ArtifactLineageView,
) -> LineageGraphView:
    status = "verified" if artifact_view.is_complete else "disputed"
    freshness = "current" if artifact_view.is_complete else "stale"
    nodes = [
        LineageGraphNode(
            id=node.artifact_id,
            kind=node.kind or "artifact",
            label=node.kind or _short_id(node.artifact_id),
            media_type=node.media_type,
            manifest_profile_sha256=node.manifest_profile_sha256,
            metadata={
                "role": node.role,
                "status": node.status,
                "byte_size": node.byte_size,
                "depth": node.depth,
            },
        )
        for node in artifact_view.nodes
    ]
    edges = [
        LineageGraphEdge(
            source_id=edge.parent_artifact_id,
            target_id=edge.child_artifact_id,
            relation=edge.role,
            source_manifest_profile_sha256=edge.parent_manifest_profile_sha256,
            target_manifest_profile_sha256=edge.child_manifest_profile_sha256,
        )
        for edge in artifact_view.edges
    ]
    payload_for_hash = {
        "lineage_id": lineage_id,
        "nodes": [node.model_dump(mode="json") for node in nodes],
        "edges": [edge.model_dump(mode="json") for edge in edges],
    }
    compact_summary = _compact_summary_from_artifact_view(artifact_view)
    return LineageGraphView(
        id=lineage_id,
        status=status,
        hash=content_hash(json.dumps(payload_for_hash, sort_keys=True), prefix=True),
        freshness=freshness,
        compact_summary=compact_summary,
        nodes=nodes,
        edges=edges,
        root_artifact_refs=list(artifact_view.root_artifact_refs),
        exports=_export_links(lineage_id),
        metadata={
            "root_artifact_ids": list(artifact_view.root_artifact_ids),
            "total_nodes": artifact_view.total_nodes,
            "total_edges": artifact_view.total_edges,
            "total_size_bytes": artifact_view.total_size_bytes,
            "missing_artifact_ids": list(artifact_view.missing_artifact_ids),
            "corrupted_artifact_ids": list(artifact_view.corrupted_artifact_ids),
        },
    )


def _compact_summary_from_artifact_view(
    artifact_view: ArtifactLineageView,
) -> list[LineageCompactSummaryItem]:
    if not artifact_view.nodes:
        return [LineageCompactSummaryItem(kind="unknown", label="No lineage nodes")]

    deepest = sorted(
        artifact_view.nodes,
        key=lambda node: (-node.depth, node.artifact_id),
    )[:3]
    roots = {
        artifact_id
        for artifact_id in artifact_view.root_artifact_ids
        if any(node.artifact_id == artifact_id for node in artifact_view.nodes)
    }
    items: list[LineageCompactSummaryItem] = []
    for node in reversed(deepest):
        kind = "source" if node.depth > 0 else "artifact"
        items.append(
            LineageCompactSummaryItem(
                kind=kind,
                label=node.kind or _short_id(node.artifact_id),
                id=node.artifact_id,
            )
        )
    for root_id in sorted(roots):
        if any(item.id == root_id for item in items):
            continue
        root_node = next(node for node in artifact_view.nodes if node.artifact_id == root_id)
        items.append(
            LineageCompactSummaryItem(
                kind="result",
                label=root_node.kind or _short_id(root_id),
                id=root_id,
            )
        )
    return items[:4]


def _compact_summary_from_runtime_nodes(
    nodes: list[LineageGraphNode],
    *,
    root_id: str,
) -> list[LineageCompactSummaryItem]:
    if not nodes:
        return [LineageCompactSummaryItem(kind="unknown", label="No lineage nodes")]
    root = next((node for node in nodes if node.id == root_id), nodes[-1])
    sources = [
        node
        for node in nodes
        if node.kind in {"source_dataset", "source_field", "dataset"} and node.id != root.id
    ][:2]
    transforms = [
        node
        for node in nodes
        if node.kind in {"transform_stage", "transform_field", "materialized_column"}
        and node.id != root.id
    ][:1]
    ordered = [*sources, *transforms, root]
    if not sources and not transforms:
        ordered = nodes[:3]
        if root not in ordered:
            ordered.append(root)
    return [
        LineageCompactSummaryItem(
            kind=_summary_kind_for_node(node),
            label=node.label,
            id=node.id,
        )
        for node in ordered[:4]
    ]


def _summary_kind_for_node(node: LineageGraphNode) -> LineageSummaryKind:
    if node.kind in {"source_dataset", "source_field", "dataset"}:
        return "source"
    if node.kind in {"transform_stage", "transform_field", "materialized_column"}:
        return "transform"
    if node.kind in {"agent", "model"}:
        return node.kind
    if node.kind in {"claim_field", "query_result_field", "world_fact"}:
        return "result"
    return "unknown"


def _untraced_lineage_view(
    *,
    lineage_id: str,
    reason_code: str,
    tracking_issue: str,
) -> LineageGraphView:
    return LineageGraphView(
        id=lineage_id,
        status="untraced",
        freshness="unknown",
        compact_summary=[
            LineageCompactSummaryItem(kind="unknown", label="Untraced quantity", id=lineage_id)
        ],
        nodes=[
            LineageGraphNode(
                id=lineage_id,
                kind="untraced",
                label="Untraced quantity",
                metadata={
                    "reason_code": reason_code,
                    "tracking_issue": tracking_issue,
                },
            )
        ],
        edges=[],
        exports=_export_links(lineage_id),
        metadata={
            "reason_code": reason_code,
            "tracking_issue": tracking_issue,
        },
    )


def _export_links(lineage_id: str) -> LineageExportLinks:
    return LineageExportLinks(
        openlineage=f"/api/v1/lineage/{lineage_id}/export/openlineage",
        prov=f"/api/v1/lineage/{lineage_id}/export/prov",
    )


def _untraced_ref(
    *,
    reason_code: str,
    tracking_issue: str,
    lineage_id: str = "untraced",
) -> LineageRef:
    return LineageRef(
        id=lineage_id,
        status="untraced",
        freshness="unknown",
        reason_code=reason_code,
        tracking_issue=tracking_issue,
        summary={"reason": reason_code},
        compact_summary=[
            LineageCompactSummaryItem(kind="unknown", label="Untraced", id=lineage_id)
        ],
    )


def _verified_artifact_ref(
    artifact_id: str,
    *,
    label: str,
    canon_read_status: str | None = None,
    selected_artifact_ref: ArtifactRef | None = None,
    artifact_ref_provenance: Literal["run_output_ref", "reader_materialized"] | None = None,
    source_run_id: str | None = None,
) -> LineageRef:
    summary = {"source": label, "artifact": artifact_id}
    if canon_read_status is not None:
        summary["canon_read_status"] = canon_read_status
    return LineageRef(
        id=f"artifact:{artifact_id}",
        status="verified",
        freshness="current",
        summary=summary,
        compact_summary=[
            LineageCompactSummaryItem(kind="source", label="Decision packet", id=artifact_id),
            LineageCompactSummaryItem(kind="result", label=label, id=f"artifact:{artifact_id}"),
        ],
        artifact_ref=selected_artifact_ref,
        artifact_ref_provenance=artifact_ref_provenance,
        source_run_id=source_run_id,
    )


def _source_contract_snapshot_by_id() -> dict[str, SourceContract]:
    global _SOURCE_CONTRACT_CACHE
    if _SOURCE_CONTRACT_CACHE is not None:
        return _SOURCE_CONTRACT_CACHE
    if not _SOURCE_CONTRACT_SNAPSHOT.exists():
        _SOURCE_CONTRACT_CACHE = {}
        return _SOURCE_CONTRACT_CACHE
    try:
        payload = json.loads(_SOURCE_CONTRACT_SNAPSHOT.read_text(encoding="utf-8"))
        contracts = load_source_contracts(payload)
    except OSError, TypeError, ValueError:
        _SOURCE_CONTRACT_CACHE = {}
        return _SOURCE_CONTRACT_CACHE
    _SOURCE_CONTRACT_CACHE = {contract.id: contract for contract in contracts}
    return _SOURCE_CONTRACT_CACHE


def _source_contract_model_from_ref(
    source_contract: SourceContractRef,
) -> SourceContract | None:
    return _source_contract_snapshot_by_id().get(source_contract.id)


def _source_contract_from_payload(
    payload: Mapping[str, Any],
) -> SourceContractRef | None:
    direct = _source_contract_from_value(payload.get("source_contract"))
    if direct is not None:
        return direct
    direct = _source_contract_from_value(payload.get("source_contract_ref"))
    if direct is not None:
        return direct
    for container_key in ("inputs", "metadata", "fabric"):
        nested = payload.get(container_key)
        if not isinstance(nested, Mapping):
            continue
        direct = _source_contract_from_value(nested.get("source_contract"))
        if direct is not None:
            return direct
        direct = _source_contract_from_value(nested.get("source_contract_ref"))
        if direct is not None:
            return direct
    return None


def _source_contract_from_value(value: object) -> SourceContractRef | None:
    if isinstance(value, Mapping):
        contract_id = value.get("id") or value.get("contract_id")
        version = value.get("version") or value.get("contract_version")
        if contract_id and version:
            return SourceContractRef(id=str(contract_id), version=str(version))
    if isinstance(value, str) and value.strip():
        return SourceContractRef(id=value.strip(), version="1.0.0")
    return None


def _decision_packet_quantities(
    payload: dict[str, Any],
    *,
    artifact_id: str,
    selected_artifact_ref: ArtifactRef,
    artifact_ref_provenance: Literal["run_output_ref", "reader_materialized"],
    source_run_id: str,
    canon_read_status: str,
) -> list[QuantityValue]:
    # The packet fields supply numeric evidence. Run lifecycle clocks stay in RunDetails.
    quantities: list[QuantityValue] = []

    simulation_results = payload.get("simulation_results")
    if isinstance(simulation_results, dict):
        for metric_id, value in sorted(simulation_results.items()):
            if _is_number(value):
                metric_text = str(metric_id)
                quantities.append(
                    _quantity(
                        point=float(value),
                        metric_id=metric_text,
                        label=metric_text,
                        path=f"decision_packet.simulation_results.{metric_text}",
                        artifact_id=artifact_id,
                        selected_artifact_ref=selected_artifact_ref,
                        artifact_ref_provenance=artifact_ref_provenance,
                        source_run_id=source_run_id,
                        canon_read_status=canon_read_status,
                    )
                )

    backtest = payload.get("backtest")
    if isinstance(backtest, dict):
        trust_score = backtest.get("trust_score")
        if _is_number(trust_score):
            quantities.append(
                _quantity(
                    point=float(trust_score),
                    metric_id="trust_score",
                    label="Backtest trust score",
                    path="decision_packet.backtest.trust_score",
                    artifact_id=artifact_id,
                    selected_artifact_ref=selected_artifact_ref,
                    artifact_ref_provenance=artifact_ref_provenance,
                    source_run_id=source_run_id,
                    canon_read_status=canon_read_status,
                )
            )

    comparisons = payload.get("metric_validation_comparison_rows")
    if isinstance(comparisons, list):
        for index, row in enumerate(comparisons):
            if isinstance(row, dict):
                quantities.extend(
                    _metric_comparison_quantities(
                        row,
                        index=index,
                        artifact_id=artifact_id,
                        selected_artifact_ref=selected_artifact_ref,
                        artifact_ref_provenance=artifact_ref_provenance,
                        source_run_id=source_run_id,
                        canon_read_status=canon_read_status,
                    )
                )

    return quantities


def _metric_comparison_quantities(
    row: dict[str, Any],
    *,
    index: int,
    artifact_id: str,
    selected_artifact_ref: ArtifactRef,
    artifact_ref_provenance: Literal["run_output_ref", "reader_materialized"],
    source_run_id: str,
    canon_read_status: str,
) -> list[QuantityValue]:
    metric_id = str(row.get("metric_id") or f"metric_{index}")
    fields = (
        "baseline_value",
        "candidate_value",
        "delta_value",
        "effect_size",
        "p_value",
        "p_adj",
        "alpha",
        "statistic",
    )
    quantities: list[QuantityValue] = []
    for field_name in fields:
        value = row.get(field_name)
        if not _is_number(value):
            continue
        quantities.append(
            _quantity(
                point=float(value),
                metric_id=f"{metric_id}.{field_name}",
                label=f"{metric_id} {field_name}",
                path=(f"decision_packet.metric_validation_comparison_rows[{index}].{field_name}"),
                artifact_id=artifact_id,
                selected_artifact_ref=selected_artifact_ref,
                artifact_ref_provenance=artifact_ref_provenance,
                source_run_id=source_run_id,
                canon_read_status=canon_read_status,
            )
        )
    return quantities


def _quantity(
    *,
    point: float,
    metric_id: str,
    label: str,
    path: str,
    artifact_id: str,
    selected_artifact_ref: ArtifactRef | None = None,
    artifact_ref_provenance: Literal["run_output_ref", "reader_materialized"] | None = None,
    source_run_id: str | None = None,
    canon_read_status: str | None = None,
) -> QuantityValue:
    return QuantityValue(
        point=point,
        unit=_unit_for_metric(metric_id),
        metric_id=metric_id,
        label=label,
        lineage=_verified_artifact_ref(
            artifact_id,
            label=path,
            canon_read_status=canon_read_status,
            selected_artifact_ref=selected_artifact_ref,
            artifact_ref_provenance=artifact_ref_provenance,
            source_run_id=source_run_id,
        ),
        quantity_class="decision",
    )


def _unit_for_metric(metric_id: str) -> UnitRef:
    lowered = metric_id.lower()
    if "duration" in lowered or lowered.endswith("_ms"):
        return UnitRef(code="ms", system="ucum", display="ms")
    if "cost" in lowered or "budget" in lowered:
        return UnitRef(code="[USD]", system="ucum", display="USD")
    if any(token in lowered for token in ("count", "nodes", "observations")):
        return UnitRef(code="1", system="ucum", display="count")
    if any(token in lowered for token in ("score", "rate", "risk", "p_value", "alpha")):
        return UnitRef(code="1", system="ucum", display="score")
    return UnitRef(code="1", system="ucum", display="value")


def _temporal_ref(started_at: datetime | None, finished_at: datetime | None) -> TemporalRef | None:
    if started_at is None and finished_at is None:
        return None
    return TemporalRef(
        valid_at=_as_utc(started_at),
        tx_at=_as_utc(finished_at or started_at),
    )


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _coverage_entry(quantity: QuantityValue) -> QuantityCoverageEntry:
    return QuantityCoverageEntry(
        path=quantity.lineage.summary.get("source", quantity.metric_id or "quantity"),
        quantity_class=quantity.quantity_class,
        status=quantity.lineage.status,
        lineage_id=quantity.lineage.id,
        metric_id=quantity.metric_id,
        reason_code=quantity.lineage.reason_code,
        tracking_issue=quantity.lineage.tracking_issue,
    )


def _coverage_summary(entries: list[QuantityCoverageEntry]) -> QuantityCoverageSummary:
    return QuantityCoverageSummary(
        total=len(entries),
        decision=sum(entry.quantity_class == "decision" for entry in entries),
        telemetry=sum(entry.quantity_class == "telemetry" for entry in entries),
        layout=sum(entry.quantity_class == "layout" for entry in entries),
        debug=sum(entry.quantity_class == "debug" for entry in entries),
        traced=sum(entry.status != "untraced" for entry in entries),
        untraced=sum(entry.status == "untraced" for entry in entries),
    )


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _short_id(value: str) -> str:
    if len(value) <= 18:
        return value
    return f"{value[:12]}...{value[-6:]}"
