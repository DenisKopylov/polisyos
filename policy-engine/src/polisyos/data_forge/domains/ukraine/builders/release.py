"""Release-bundle and intervention payload builders for Ukraine."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from polisyos.data_forge.domains.ukraine.manifests import (
    ArtifactRecord,
    BuildRunManifest,
    D5ReleaseContentRef,
    D5ReleaseHandoffRequest,
    D5ReleaseProducerFacts,
    ReleaseManifest,
    ValidationFinding,
    _make_validation_finding,
    write_manifest,
)
from polisyos.data_forge.domains.ukraine.models import PipelineConfig, StageId
from polisyos.data_forge.domains.ukraine.resources import directory_size_bytes
from polisyos.data_forge.kernel.io import ensure_dirs

from .common import (
    _GRAPH_EDGE_DIAGNOSTIC_COLUMNS,
    _GRAPH_EDGE_METADATA_COLUMNS,
    StageBuildResult,
    _coerce_string_series,
    _edge_weight_by_node,
    _ensure_agent_numeric_columns,
    _sanitize_numeric_series,
)
from .io import (
    _directory_file_size_gib,
    _stage_dir,
    _write_json,
    _write_npz,
)


def _build_embedding_matrix(frame: pd.DataFrame, n_components: int) -> np.ndarray:
    numeric = frame.select_dtypes(include=["number"]).fillna(0.0)
    if numeric.empty:
        base = np.ones((max(1, len(frame)), 1), dtype=float)
    else:
        base = numeric.to_numpy(dtype=float)
    centered = base - base.mean(axis=0, keepdims=True)
    u, s, _ = np.linalg.svd(centered, full_matrices=False)
    embedding = u[:, : min(n_components, u.shape[1])] * s[: min(n_components, len(s))]
    if embedding.shape[1] < n_components:
        padding = np.zeros((embedding.shape[0], n_components - embedding.shape[1]), dtype=float)
        embedding = np.concatenate([embedding, padding], axis=1)
    return embedding


def _load_npz_artifact(path: Path) -> dict[str, Any]:
    with np.load(path, allow_pickle=True) as loaded:
        return {key: loaded[key] for key in loaded.files}


def _artifact_for_path(
    records: list[ArtifactRecord],
    path: Path,
    *,
    label: str,
    owner: str = "D1",
) -> ArtifactRecord:
    """Select exactly one recorded artifact for a canonical path."""
    target = path.resolve()
    matches = [record for record in records if Path(record.path).resolve() == target]
    if len(matches) != 1:
        raise ValueError(f"D5 {owner} evidence: expected one recorded {label} artifact")
    return matches[0]


def _require_artifact_current(
    record: ArtifactRecord,
    path: Path,
    *,
    label: str,
    owner: str = "D1",
) -> ArtifactRecord:
    """Require current bytes to match their producer-recorded content identity."""
    try:
        current = ArtifactRecord.from_path(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"D5 {owner} evidence: cannot verify {label}") from exc
    if (
        not current.sha256
        or current.sha256 != record.sha256
        or current.size_bytes != record.size_bytes
    ):
        raise ValueError(f"D5 {owner} evidence: {label} content differs from its producer record")
    return record


def _validate_ordered_graph_arrays(
    arrays: dict[str, Any],
    record: ArtifactRecord,
    *,
    label: str,
) -> None:
    """Check ordered graph endpoints, event counts and optional row lineage."""
    required_keys = {
        "node_ids",
        "src_ids",
        "dst_ids",
        "src_index",
        "dst_index",
        "weight",
        "period_id",
        "event_count",
    }
    diagnostic_keys = set(_GRAPH_EDGE_DIAGNOSTIC_COLUMNS)
    allowed_keys = required_keys | set(_GRAPH_EDGE_METADATA_COLUMNS) | diagnostic_keys
    if not (required_keys | diagnostic_keys).issubset(arrays) or set(arrays) - allowed_keys:
        raise ValueError(f"D5 D1 evidence: {label} graph fields are incomplete")
    node_ids = np.asarray(arrays["node_ids"], dtype=object).astype(str)
    src_ids = np.asarray(arrays["src_ids"], dtype=object).astype(str)
    dst_ids = np.asarray(arrays["dst_ids"], dtype=object).astype(str)
    src_index = np.asarray(arrays["src_index"], dtype=int)
    dst_index = np.asarray(arrays["dst_index"], dtype=int)
    weights = np.asarray(arrays["weight"], dtype=float)
    periods = np.asarray(arrays["period_id"], dtype=object)
    event_counts = np.asarray(arrays["event_count"], dtype=float)
    edge_count = len(weights)
    edge_arrays = [src_ids, dst_ids, src_index, dst_index, periods, event_counts]
    edge_arrays.extend(
        np.asarray(arrays[key])
        for key in set(arrays) - {"node_ids"} - required_keys - diagnostic_keys
    )
    if any(len(values) != edge_count for values in edge_arrays):
        raise ValueError(f"D5 D1 evidence: {label} graph arrays are misaligned")
    input_edge_count = int(np.asarray(arrays["input_edge_count"]).item())
    accepted_edge_count = int(np.asarray(arrays["accepted_edge_count"]).item())
    rejected_edge_count = int(np.asarray(arrays["rejected_edge_count"]).item())
    rejected_edge_rows = np.asarray(arrays["rejected_edge_rows"], dtype=str)
    try:
        rejection_reasons = json.loads(str(arrays["rejected_edge_reason_counts"]))
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"D5 D1 evidence: {label} graph rejection diagnostics are invalid"
        ) from exc
    if (
        min(input_edge_count, accepted_edge_count, rejected_edge_count) < 0
        or input_edge_count != accepted_edge_count + rejected_edge_count
        or accepted_edge_count != edge_count
        or rejected_edge_count != len(rejected_edge_rows)
        or not isinstance(rejection_reasons, dict)
        or sum(int(value) for value in rejection_reasons.values()) != rejected_edge_count
    ):
        raise ValueError(f"D5 D1 evidence: {label} graph rejection diagnostics do not reconcile")
    if not np.isfinite(weights).all():
        raise ValueError(f"D5 D1 evidence: {label} graph has non-finite weights")
    if (
        not np.isfinite(event_counts).all()
        or (event_counts < 1).any()
        or not np.equal(event_counts, np.floor(event_counts)).all()
    ):
        raise ValueError(f"D5 D1 evidence: {label} graph has invalid event counts")
    if edge_count and (
        (src_index < 0).any()
        or (dst_index < 0).any()
        or (src_index >= len(node_ids)).any()
        or (dst_index >= len(node_ids)).any()
        or not np.array_equal(node_ids[src_index], src_ids)
        or not np.array_equal(node_ids[dst_index], dst_ids)
    ):
        raise ValueError(f"D5 D1 evidence: {label} graph indexes do not match ordered IDs")
    nnz = int(np.count_nonzero(weights))
    if record.nnz is None or record.nnz != nnz:
        raise ValueError(f"D5 D1 evidence: {label} graph nnz differs from its D1 record")


def _completed_graph_stage(
    config: PipelineConfig, stage: StageId
) -> tuple[BuildRunManifest, ArtifactRecord]:
    """Read the exact stage result whose files the graph consumer uses."""
    label = "D0" if stage == StageId.D0_P0 else "D1"
    path = config.build_root.manifests_dir / f"build_run_{stage.value}.json"
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"D5 {label} evidence: missing or unsafe run manifest")
    try:
        raw = path.read_bytes()
        manifest = BuildRunManifest.model_validate_json(raw)
    except (OSError, ValueError) as exc:
        raise ValueError(f"D5 {label} evidence: invalid run manifest") from exc
    if (
        manifest.stage_id != stage
        or manifest.status != "completed"
        or manifest.errors
        or any(finding.severity.lower() == "error" for finding in manifest.findings)
    ):
        raise ValueError(f"D5 {label} evidence: an error-free completed run is required")
    return manifest, ArtifactRecord(
        path=str(path), sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw)
    )


def _verified_d0_release_records(
    config: PipelineConfig, registry_record: ArtifactRecord
) -> list[ArtifactRecord]:
    """Bind the additional registry, geography and network files used directly by D5."""
    stage = _stage_dir(config.build_root, StageId.D0_P0)
    manifest, receipt = _completed_graph_stage(config, StageId.D0_P0)
    records = [receipt]
    for name in (
        "agent_registry_runtime.parquet",
        "cell_registry_region_sector.parquet",
        "geo_index_runtime.parquet",
        "runtime_bundle_manifest.json",
        "slot_family_manifest.json",
        "budget_graph_sparse.npz",
        "procurement_graph_sparse.npz",
    ):
        path = stage / name
        record = _artifact_for_path(manifest.outputs, path, label=name, owner="D0")
        if name == "agent_registry_runtime.parquet":
            # Already read and content-verified against the D1 input.
            if (record.sha256, record.size_bytes) != (
                registry_record.sha256,
                registry_record.size_bytes,
            ):
                raise ValueError("D5 D0 evidence: D1 used a different agent registry")
        else:
            records.append(_require_artifact_current(record, path, label=name, owner="D0"))
    return records


def _verified_d1_graph_inputs(
    config: PipelineConfig,
    *,
    release: bool = False,
) -> tuple[dict[str, dict[str, Any]], list[ArtifactRecord], pd.DataFrame]:
    """Recompute D1 linkage and return content-bound inputs and graph arrays."""
    from polisyos.data_forge.domains.ukraine.builders.sources import (
        _build_d1_graph_layers,
        _has_d1_participant_coverage,
    )

    build_root = config.build_root
    runtime_stage = _stage_dir(build_root, StageId.D0_P0)
    d1_stage = _stage_dir(build_root, StageId.D1)
    d1_manifest, manifest_record = _completed_graph_stage(config, StageId.D1)

    registry_path = runtime_stage / "agent_registry_runtime.parquet"
    registry_record = _artifact_for_path(
        d1_manifest.inputs,
        registry_path,
        label="runtime registry input",
    )
    _require_artifact_current(registry_record, registry_path, label="runtime registry input")
    try:
        runtime_agents = pd.read_parquet(registry_path)
    except Exception as exc:
        raise ValueError("D5 D1 evidence: cannot read runtime registry input") from exc
    current_registry_record = ArtifactRecord.from_path(registry_path)
    if (
        current_registry_record.sha256 != registry_record.sha256
        or current_registry_record.size_bytes != registry_record.size_bytes
    ):
        raise ValueError("D5 D1 evidence: runtime registry changed while being read")
    registry = runtime_agents
    runtime_agents = _ensure_agent_numeric_columns(registry)

    source_frames: dict[str, pd.DataFrame] = {}
    verified_inputs = [manifest_record, registry_record]
    for source_id in ("dps_tax_risk", "customs_trade", "nszu_payments"):
        source = config.sources[source_id]
        source_path = build_root.normalized_dir / source_id / source.normalized_artifact
        source_record = _artifact_for_path(
            d1_manifest.inputs,
            source_path,
            label=f"{source_id} input",
        )
        _require_artifact_current(source_record, source_path, label=f"{source_id} input")
        try:
            frame = pd.read_parquet(source_path)
        except Exception as exc:
            raise ValueError(f"D5 D1 evidence: cannot read {source_id} input") from exc
        current_source_record = ArtifactRecord.from_path(source_path)
        if (
            current_source_record.sha256 != source_record.sha256
            or current_source_record.size_bytes != source_record.size_bytes
        ):
            raise ValueError(f"D5 D1 evidence: {source_id} changed while being read")
        source_frames[source_id] = frame
        verified_inputs.append(source_record)

    graph_layers, _node_ids, linkage = _build_d1_graph_layers(
        runtime_agents=runtime_agents,
        tax_risk=source_frames["dps_tax_risk"],
        trade=source_frames["customs_trade"],
        nszu=source_frames["nszu_payments"],
    )
    reported_linkage = d1_manifest.metrics.get("participant_linkage")
    if not isinstance(reported_linkage, dict):
        raise ValueError("D5 D1 evidence: D1 linkage metrics are absent")
    threshold = float(config.stages[StageId.D1.value].coverage_threshold)
    reported_threshold = d1_manifest.metrics.get("participant_row_coverage_threshold")
    if (
        not isinstance(reported_threshold, int | float)
        or isinstance(reported_threshold, bool)
        or not math.isfinite(float(reported_threshold))
        or not math.isfinite(threshold)
        or not math.isclose(float(reported_threshold), threshold, rel_tol=0.0, abs_tol=1e-12)
    ):
        raise ValueError("D5 D1 evidence: D1 coverage threshold is stale")
    if reported_linkage != linkage:
        raise ValueError("D5 D1 evidence: participant linkage claims do not reconcile")
    for source_id, metrics in linkage.items():
        if not _has_d1_participant_coverage(metrics, threshold):
            raise ValueError(f"D5 D1 evidence: {source_id} linked coverage is below threshold")

    for layer, filename in (
        ("trade", "trade_graph_sparse.npz"),
        ("distress", "distress_graph_sparse.npz"),
        ("public_service", "public_service_graph_sparse.npz"),
    ):
        path = d1_stage / filename
        record = _artifact_for_path(d1_manifest.outputs, path, label=f"{layer} graph output")
        arrays = graph_layers[layer]
        _validate_ordered_graph_arrays(arrays, record, label=layer)
        expected_buffer = BytesIO()
        np.savez_compressed(expected_buffer, **arrays)
        expected_size = expected_buffer.tell()
        expected_digest = hashlib.sha256(expected_buffer.getbuffer()).hexdigest()
        try:
            current_record = ArtifactRecord.from_path(path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"D5 D1 evidence: cannot verify {layer} graph output") from exc
        if (
            current_record.sha256 != record.sha256
            or current_record.size_bytes != record.size_bytes
            or current_record.sha256 != expected_digest
            or current_record.size_bytes != expected_size
        ):
            raise ValueError(f"D5 D1 evidence: {layer} graph does not match recomputed D1 bytes")
        verified_inputs.append(record)
    if release:
        verified_inputs.extend(_verified_d0_release_records(config, registry_record))
    return graph_layers, verified_inputs, registry


def _bundle_content_records(bundle_dir: Path) -> dict[str, ArtifactRecord]:
    records: dict[str, ArtifactRecord] = {}
    for item in sorted(bundle_dir.iterdir(), key=lambda path: path.name):
        if not item.is_file():
            continue
        records[item.name] = ArtifactRecord.from_path(item)
    return records


def _safe_first(values: pd.Series, default: str) -> str:
    cleaned = values.dropna().astype(str).str.strip()
    cleaned = cleaned.loc[cleaned != ""]
    if cleaned.empty:
        return default
    return str(cleaned.iloc[0])


def _build_agent_embeddings(
    runtime_agents: pd.DataFrame,
    *,
    graph_layers: dict[str, dict[str, Any]],
) -> tuple[np.ndarray, pd.DataFrame]:
    frame = _ensure_agent_numeric_columns(runtime_agents)
    if "agent_id" not in frame.columns:
        frame["agent_id"] = [f"agent::{idx:08d}" for idx in range(len(frame))]
    for layer_name, arrays in graph_layers.items():
        degree_map = _edge_weight_by_node(arrays) if arrays else {}
        frame[f"{layer_name}_degree"] = (
            frame["agent_id"].astype(str).map(degree_map).fillna(0.0).astype(float)
        )
    if "cell_id" in frame.columns:
        cell_sizes = frame.groupby("cell_id")["agent_id"].transform("count").astype(float)
        frame["cell_population_proxy"] = cell_sizes
    else:
        frame["cell_population_proxy"] = 1.0
    embedding = _build_embedding_matrix(frame, 32)
    return embedding, frame


def _build_cell_embeddings(
    cell_registry: pd.DataFrame,
    *,
    calibrated_households: pd.DataFrame | None = None,
) -> tuple[np.ndarray, pd.DataFrame]:
    frame = cell_registry.copy()
    if "region_numeric" not in frame.columns:
        region_codes = _coerce_string_series(frame, "region_code", fill="0")
        region_map = {value: index for index, value in enumerate(sorted(region_codes.unique()))}
        frame["region_numeric"] = region_codes.map(region_map).astype(float)
    if "sector_numeric" not in frame.columns:
        sector_codes = _coerce_string_series(frame, "sector_id", fill="unknown")
        sector_map = {value: index for index, value in enumerate(sorted(sector_codes.unique()))}
        frame["sector_numeric"] = sector_codes.map(sector_map).astype(float)
    if (
        calibrated_households is not None
        and not calibrated_households.empty
        and "cell_id" in calibrated_households.columns
    ):
        household_features = calibrated_households.copy()
        household_features = household_features.groupby("cell_id", as_index=False).mean(
            numeric_only=True
        )
        frame = frame.merge(household_features, on="cell_id", how="left", suffixes=("", "_hh"))
    for column in frame.columns:
        if column == "cell_id":
            continue
        if frame[column].dtype == object:
            continue
        frame[column] = _sanitize_numeric_series(frame[column], fill=0.0)
    embedding = _build_embedding_matrix(frame, 16)
    return embedding, frame


def _bundle_graph_scalar(value: Any) -> Any:
    """Return an optional edge value in a deterministic JSON-safe scalar form."""
    if isinstance(value, np.generic):
        value = value.item()
    if value is None:
        return None
    try:
        missing = pd.isna(value)
    except (TypeError, ValueError):
        missing = False
    if isinstance(missing, (bool, np.bool_)) and missing:
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    return str(value)


def _graph_group_token(value: Any) -> tuple[str, str]:
    scalar = _bundle_graph_scalar(value)
    return type(scalar).__name__, repr(scalar)


def _observed_cell_group_id(cell_id: object) -> str | None:
    """Return a namespaced group for a real cell locator, leaving unknowns unbound."""
    missing = pd.isna(cell_id)
    if not isinstance(missing, (bool, np.bool_)) or bool(missing):
        return None
    value = str(cell_id).strip()
    if value.casefold() in {"", "<na>", "nan", "none", "null", "unknown"}:
        return None
    return value if value.startswith("cell::") else f"cell::{value}"


def _agent_group_id(agent_id: object, cell_groups: dict[str, str]) -> str:
    """Group located agents by cell and retain unlocated agents as distinct identities."""
    missing = pd.isna(agent_id)
    if not isinstance(missing, (bool, np.bool_)) or bool(missing):
        raise ValueError("D5 graph endpoint has no observed agent identity")
    agent = str(agent_id).strip()
    if agent.casefold() in {"", "<na>", "nan", "none", "null", "unknown"}:
        raise ValueError("D5 graph endpoint has no observed agent identity")
    return cell_groups.get(agent, f"unlocated-agent::{agent}")


def _build_graph_compression_bundle(
    runtime_agents: pd.DataFrame,
    *,
    graph_layers: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if "agent_id" not in runtime_agents.columns:
        runtime_agents = runtime_agents.copy()
        runtime_agents["agent_id"] = [f"agent::{idx:08d}" for idx in range(len(runtime_agents))]
    cell_observations: dict[str, set[str | None]] = {}
    if "cell_id" in runtime_agents.columns:
        for agent_id, cell_id in runtime_agents[["agent_id", "cell_id"]].itertuples(index=False):
            agent_missing = pd.isna(agent_id)
            if not isinstance(agent_missing, (bool, np.bool_)) or bool(agent_missing):
                continue
            agent_key = str(agent_id).strip()
            if agent_key.casefold() in {"", "<na>", "nan", "none", "null", "unknown"}:
                continue
            cell_observations.setdefault(agent_key, set()).add(_observed_cell_group_id(cell_id))

    group_map: dict[str, str] = {}
    for agent_key, observed_groups in cell_observations.items():
        if len(observed_groups) > 1:
            raise ValueError("D5 runtime registry has conflicting cell assignments for one agent")
        observed_group = next(iter(observed_groups))
        if observed_group is not None:
            group_map[agent_key] = observed_group

    layer_payloads: list[dict[str, Any]] = []
    degree_preservation_scores: list[float] = []
    weight_errors: list[float] = []
    overlap_scores: list[float] = []
    grouping_columns = (
        "period_id",
        "source_snapshot_id",
        "schema_version",
        "unit",
        "relationship",
        "relationship_id",
        "status",
        "region_code",
        "territory_code",
        "geography_id",
    )
    for layer_name, arrays in graph_layers.items():
        if not arrays:
            continue
        src_ids = np.asarray(
            arrays.get("src_ids", np.asarray([], dtype=object)), dtype=object
        ).astype(str)
        dst_ids = np.asarray(
            arrays.get("dst_ids", np.asarray([], dtype=object)), dtype=object
        ).astype(str)
        weights = np.asarray(arrays.get("weight", np.asarray([], dtype=float)), dtype=float)
        if len(src_ids) == 0:
            continue
        event_counts = np.asarray(arrays.get("event_count", np.ones(len(weights))), dtype=np.int64)
        periods = np.asarray(arrays.get("period_id", np.full(len(weights), None)), dtype=object)
        metadata = {
            column: np.asarray(arrays[column], dtype=object)
            for column in _GRAPH_EDGE_METADATA_COLUMNS
            if column in arrays and column not in {"event_count", "record_hash", "key"}
        }
        record_hashes = (
            np.asarray(arrays["record_hash"], dtype=object) if "record_hash" in arrays else None
        )
        edge_keys = np.asarray(arrays["key"], dtype=object) if "key" in arrays else None
        edge_rows: dict[tuple[Any, ...], dict[str, Any]] = {}
        for index, (src, dst, weight, event_count) in enumerate(
            zip(src_ids, dst_ids, weights, event_counts, strict=True)
        ):
            src_group = _agent_group_id(src, group_map)
            dst_group = _agent_group_id(dst, group_map)
            row_metadata = {
                column: _bundle_graph_scalar(values[index]) for column, values in metadata.items()
            }
            row_metadata["period_id"] = _bundle_graph_scalar(periods[index])
            stratum_values = [row_metadata.get(column) for column in grouping_columns]
            group_token = tuple(_graph_group_token(value) for value in stratum_values)
            group_key = (group_token, src_group, dst_group)
            row = edge_rows.setdefault(
                group_key,
                {
                    "src_group": src_group,
                    "dst_group": dst_group,
                    "metadata": row_metadata,
                    "weights": [],
                    "event_count": 0,
                    "source_record_hashes": [],
                    "edge_keys": [],
                },
            )
            row["weights"].append(float(weight))
            row["event_count"] += int(event_count)
            if record_hashes is not None:
                value = _bundle_graph_scalar(record_hashes[index])
                if value is not None:
                    row["source_record_hashes"].append(value)
            if edge_keys is not None:
                value = _bundle_graph_scalar(edge_keys[index])
                if value is not None:
                    row["edge_keys"].append(value)

        compressed_edges: list[dict[str, Any]] = []
        for group_key in sorted(edge_rows, key=repr):
            row = edge_rows[group_key]
            hashes = sorted(row["source_record_hashes"], key=_graph_group_token)
            keys = sorted(row["edge_keys"], key=_graph_group_token)
            compressed_row = {
                "src_group": row["src_group"],
                "dst_group": row["dst_group"],
                "weight": float(math.fsum(sorted(row["weights"]))),
                "event_count": row["event_count"],
                "source_record_hashes": hashes,
                "source_record_hash_count": len(hashes),
                "edge_keys": keys,
            }
            compressed_row.update(
                {column: value for column, value in row["metadata"].items() if column in arrays}
            )
            compressed_edges.append(compressed_row)

        grouped = pd.DataFrame(
            {
                "src_group": [_agent_group_id(src, group_map) for src in src_ids],
                "dst_group": [_agent_group_id(dst, group_map) for dst in dst_ids],
                "weight": weights,
            }
        )
        compressed = pd.DataFrame(
            [
                {
                    "src_group": row["src_group"],
                    "dst_group": row["dst_group"],
                    "weight": row["weight"],
                }
                for row in compressed_edges
            ]
        )
        original_group_degree = (
            (
                grouped.groupby("src_group")["weight"].sum().abs()
                + grouped.groupby("dst_group")["weight"].sum().abs()
            )
            .groupby(level=0)
            .sum()
        )
        compressed_group_degree = (
            (
                compressed.groupby("src_group")["weight"].sum().abs()
                + compressed.groupby("dst_group")["weight"].sum().abs()
            )
            .groupby(level=0)
            .sum()
        )
        all_groups = sorted(
            set(original_group_degree.index).union(set(compressed_group_degree.index))
        )
        original_vector = np.asarray(
            [float(original_group_degree.get(group, 0.0)) for group in all_groups], dtype=float
        )
        compressed_vector = np.asarray(
            [float(compressed_group_degree.get(group, 0.0)) for group in all_groups], dtype=float
        )
        total_degree = max(float(np.abs(original_vector).sum()), 1e-9)
        degree_preservation = max(
            0.0,
            1.0 - float(np.abs(original_vector - compressed_vector).sum() / total_degree),
        )
        total_original_weight = float(np.abs(weights).sum())
        total_compressed_weight = float(np.abs(compressed["weight"].to_numpy(dtype=float)).sum())
        weight_error = (
            abs(total_original_weight - total_compressed_weight) / total_original_weight
            if total_original_weight
            else float(total_compressed_weight != 0)
        )
        top_original = set(
            grouped.groupby("src_group")["weight"]
            .sum()
            .abs()
            .sort_values(ascending=False)
            .head(10)
            .index.tolist()
        )
        top_compressed = set(
            compressed.groupby("src_group")["weight"]
            .sum()
            .abs()
            .sort_values(ascending=False)
            .head(10)
            .index.tolist()
        )
        neighborhood_overlap = (
            float(len(top_original & top_compressed) / max(len(top_original | top_compressed), 1))
            if top_original or top_compressed
            else 1.0
        )
        degree_preservation_scores.append(degree_preservation)
        weight_errors.append(weight_error)
        overlap_scores.append(neighborhood_overlap)
        layer_payloads.append(
            {
                "layer_id": layer_name,
                "coarsening_strategy": "cell_aware_sparse_coarsening",
                "n_original_edges": len(weights),
                "n_original_events": int(event_counts.sum()),
                "n_compressed_edges": len(compressed_edges),
                "n_compressed_events": sum(row["event_count"] for row in compressed_edges),
                "n_supernodes": len(all_groups),
                "compressed_edges": compressed_edges,
                "degree_preservation_score": degree_preservation,
                "edge_weight_reconstruction_error": weight_error,
                "neighborhood_overlap_stability": neighborhood_overlap,
            }
        )
    aggregate_degree = (
        float(np.mean(degree_preservation_scores)) if degree_preservation_scores else 1.0
    )
    aggregate_weight_error = float(np.mean(weight_errors)) if weight_errors else 0.0
    aggregate_overlap = float(np.mean(overlap_scores)) if overlap_scores else 1.0
    return {
        "schema_version": "1.1",
        "method": "deterministic_spectral_factor_with_cell_coarsening",
        "layers": layer_payloads,
        "fidelity_metrics": {
            "degree_preservation_score": aggregate_degree,
            "edge_weight_reconstruction_error": aggregate_weight_error,
            "neighborhood_overlap_stability": aggregate_overlap,
            "downstream_policy_response_stability": {
                "status": "not_established",
                "reason": "requires the absent D5 downstream bridge and consumer",
            },
        },
    }


def _build_d5_release_handoff_request(
    *,
    cell_registry: pd.DataFrame,
    graph_compression_bundle: dict[str, Any],
    content_refs: dict[str, ArtifactRecord],
    release_root: Path,
) -> D5ReleaseHandoffRequest:
    """Build the strict, non-authoritative D5 producer handoff contract."""

    return D5ReleaseHandoffRequest(
        declared_release_root=str(release_root),
        producer_facts=D5ReleaseProducerFacts(
            primary_region_id=_safe_first(
                cell_registry.get("region_code", pd.Series(dtype=str)), "00"
            ),
            primary_sector_id=_safe_first(
                cell_registry.get("sector_id", pd.Series(dtype=str)), "unknown"
            ),
            graph_compression_degree_preservation_score=graph_compression_bundle[
                "fidelity_metrics"
            ]["degree_preservation_score"],
            graph_compression_edge_weight_reconstruction_error=graph_compression_bundle[
                "fidelity_metrics"
            ]["edge_weight_reconstruction_error"],
        ),
        content_refs={
            name: D5ReleaseContentRef.from_artifact_record(record)
            for name, record in sorted(content_refs.items())
        },
    )


def build_d5_stage(config: PipelineConfig) -> StageBuildResult:
    """Build D5 producer artifacts and a neutral downstream handoff request."""

    build_root = config.build_root
    stage_dir = _stage_dir(build_root, StageId.D5)
    ensure_dirs(stage_dir)
    runtime_stage = _stage_dir(build_root, StageId.D0_P0)
    calibration_stage = _stage_dir(build_root, StageId.D2)
    d3_stage = _stage_dir(build_root, StageId.D3)
    d4_stage = _stage_dir(build_root, StageId.D4)
    d1_graph_layers, d1_input_records, runtime_agents = _verified_d1_graph_inputs(
        config, release=True
    )
    cell_registry = pd.read_parquet(runtime_stage / "cell_registry_region_sector.parquet")
    calibrated_household_cells = None
    calibrated_household_cells_path = d3_stage / "calibrated_household_cells.parquet"
    if calibrated_household_cells_path.exists():
        calibrated_household_cells = pd.read_parquet(calibrated_household_cells_path)
    graph_layers = {
        "budget": _load_npz_artifact(runtime_stage / "budget_graph_sparse.npz"),
        "procurement": _load_npz_artifact(runtime_stage / "procurement_graph_sparse.npz"),
        "trade": d1_graph_layers["trade"],
        "distress": d1_graph_layers["distress"],
        "public_service": d1_graph_layers["public_service"],
    }

    outputs: dict[str, ArtifactRecord] = {}
    agent_embedding, enriched_agent_frame = _build_agent_embeddings(
        runtime_agents,
        graph_layers=graph_layers,
    )
    outputs["agent_embedding_32d.npz"] = _write_npz(
        stage_dir / "agent_embedding_32d.npz",
        agent_id=enriched_agent_frame.get(
            "agent_id",
            pd.Series([f"agent::{idx:08d}" for idx in range(len(enriched_agent_frame))]),
        ).to_numpy(dtype=object),
        embedding=agent_embedding,
    )
    cell_embedding, enriched_cell_frame = _build_cell_embeddings(
        cell_registry,
        calibrated_households=calibrated_household_cells,
    )
    outputs["cell_prototype_embeddings.npz"] = _write_npz(
        stage_dir / "cell_prototype_embeddings.npz",
        cell_id=enriched_cell_frame["cell_id"].to_numpy(dtype=object),
        embedding=cell_embedding,
    )
    graph_compression_bundle = _build_graph_compression_bundle(
        runtime_agents,
        graph_layers=graph_layers,
    )
    outputs["graph_compression_bundle.json"] = ArtifactRecord.from_path(
        _write_json(stage_dir / "graph_compression_bundle.json", graph_compression_bundle)
    )
    handoff_content_refs = {
        "cell_registry": ArtifactRecord.from_path(
            runtime_stage / "cell_registry_region_sector.parquet"
        ),
        "d4_governance_request": ArtifactRecord.from_path(d4_stage / "d4_governance_request.json"),
        "graph_compression_bundle": outputs["graph_compression_bundle.json"],
    }
    handoff_request = _build_d5_release_handoff_request(
        cell_registry=cell_registry,
        graph_compression_bundle=graph_compression_bundle,
        content_refs=handoff_content_refs,
        release_root=stage_dir,
    )
    outputs["d5_release_handoff_request.json"] = ArtifactRecord.from_path(
        _write_json(stage_dir / "d5_release_handoff_request.json", handoff_request)
    )

    release_dirs = {
        "runtime_bundle_v1": stage_dir / "runtime_bundle_v1",
        "calibration_bundle_v1": stage_dir / "calibration_bundle_v1",
        "method_contract_bundle_v1": stage_dir / "method_contract_bundle_v1",
        "embedding_bundle_v1": stage_dir / "embedding_bundle_v1",
    }
    for directory in release_dirs.values():
        ensure_dirs(directory)

    copy_plan = {
        "runtime_bundle_v1": [
            runtime_stage / "runtime_bundle_manifest.json",
            runtime_stage / "slot_family_manifest.json",
            runtime_stage / "agent_registry_runtime.parquet",
            runtime_stage / "cell_registry_region_sector.parquet",
            runtime_stage / "geo_index_runtime.parquet",
        ],
        "calibration_bundle_v1": [
            calibration_stage / "calibration_bundle_manifest.json",
            calibration_stage / "observation_panel_monthly.parquet",
            calibration_stage / "observation_panel_annual.parquet",
        ],
        "method_contract_bundle_v1": [
            calibration_stage / "observation_to_contract_manifest.json",
            calibration_stage / "network_contract_bundle_v1.json",
            calibration_stage / "network_causal_contract_bundle_v1.json",
            calibration_stage / "bounds_estimation_bundle_v1.json",
            calibration_stage / "backtest_plan_bundle.json",
        ],
        "embedding_bundle_v1": [
            stage_dir / "agent_embedding_32d.npz",
            stage_dir / "cell_prototype_embeddings.npz",
            stage_dir / "graph_compression_bundle.json",
        ],
    }
    for bundle_name, sources in copy_plan.items():
        for source_path in sources:
            if source_path.exists():
                shutil.copy2(source_path, release_dirs[bundle_name] / source_path.name)

    bundle_records = {
        bundle_name: ArtifactRecord(path=str(path), size_bytes=directory_size_bytes(path))
        for bundle_name, path in release_dirs.items()
    }
    bundle_contents = {
        bundle_name: _bundle_content_records(path) for bundle_name, path in release_dirs.items()
    }
    release_manifest = ReleaseManifest(
        bundles=bundle_records,
        bundle_contents=bundle_contents,
        evidence_refs={
            **handoff_content_refs,
            "d5_release_handoff_request": outputs["d5_release_handoff_request.json"],
        },
        metrics={
            "runtime_bundle_size_gib": _directory_file_size_gib(release_dirs["runtime_bundle_v1"]),
            "calibration_bundle_size_gib": _directory_file_size_gib(
                release_dirs["calibration_bundle_v1"]
            ),
            "contract_bundle_size_gib": _directory_file_size_gib(
                release_dirs["method_contract_bundle_v1"]
            ),
            "compression_degree_preservation_score": graph_compression_bundle["fidelity_metrics"][
                "degree_preservation_score"
            ],
            "compression_edge_weight_reconstruction_error": graph_compression_bundle[
                "fidelity_metrics"
            ]["edge_weight_reconstruction_error"],
            "compression_neighborhood_overlap_stability": graph_compression_bundle[
                "fidelity_metrics"
            ]["neighborhood_overlap_stability"],
        },
        validation=[],
        lineage={
            "authority_purpose": "producer_bundle_inventory",
            "capability_state": "bridge_missing",
            "consumer_state": "consumer_missing",
            "may_not_use_for": [
                "legal_intervention_compilation",
                "governance_admissibility",
                "release_acceptance",
                "publication",
            ],
            "runtime_manifest": str(runtime_stage / "runtime_bundle_manifest.json"),
            "calibration_manifest": str(calibration_stage / "calibration_bundle_manifest.json"),
            "d4_governance_request": str(d4_stage / "d4_governance_request.json"),
        },
    )
    release_manifest_path = stage_dir / "release_manifest_v1.json"
    findings: list[ValidationFinding] = [
        _make_validation_finding(
            severity="warning",
            code="downstream_release_authority_not_established",
            message=(
                "D5 produced a bundle inventory only; Lex compilation, Foundry acceptance, "
                "and publication remain unavailable until a downstream bridge consumes the handoff."
            ),
        )
    ]
    if float(graph_compression_bundle["fidelity_metrics"]["degree_preservation_score"]) < 0.85:
        findings.append(
            _make_validation_finding(
                severity="error",
                code="compression_degree_preservation_below_threshold",
                message="graph compression degree preservation fell below the minimum release threshold",
            )
        )
    if (
        float(graph_compression_bundle["fidelity_metrics"]["edge_weight_reconstruction_error"])
        > 0.15
    ):
        findings.append(
            _make_validation_finding(
                severity="error",
                code="compression_edge_weight_error_above_threshold",
                message="graph compression edge-weight reconstruction error exceeds the release threshold",
            )
        )
    release_manifest = release_manifest.model_copy(
        update={
            "validation": findings,
        }
    )
    write_manifest(release_manifest_path, release_manifest)
    outputs["release_manifest_v1.json"] = ArtifactRecord.from_path(release_manifest_path)
    for bundle_name, record in bundle_records.items():
        outputs[f"{bundle_name}/"] = record

    if float(release_manifest.metrics["runtime_bundle_size_gib"]) >= 25.0:
        findings.append(
            _make_validation_finding(
                severity="warning",
                code="runtime_bundle_size_budget_exceeded",
                message="runtime bundle size exceeds 25 GiB target budget",
            )
        )
    return StageBuildResult(
        outputs=outputs,
        findings=findings,
        metrics=release_manifest.metrics,
        manifest_paths=[release_manifest_path],
        inputs=d1_input_records,
    )


__all__ = ("build_d5_stage",)
