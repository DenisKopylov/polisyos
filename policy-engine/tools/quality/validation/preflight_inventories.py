"""Collect artifact, schema and importer inventories and replay checkpoints."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import pickle
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Any

from tools.lib.fs import atomic_write_bytes, atomic_write_json
from tools.quality.validation.decomposition_preflight_public_surface import (
    build_public_surface_snapshot,
)
from tools.quality.validation.preflight_runtime_bindings import (
    _runtime_relative_import,
)

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


def collect_pickle_inventory() -> dict[str, Any]:
    from tools.quality.validation import decomposition_preflight as preflight

    call_sites: list[dict[str, Any]] = []
    for path in preflight._iter_text_files("src", "tools"):
        if path.suffix != ".py":
            continue
        for line_no, line in enumerate(preflight._read_text(path).splitlines(), start=1):
            matches = [pattern for pattern in preflight.PICKLE_PATTERNS if pattern in line]
            if matches:
                call_sites.append(
                    {
                        "path": preflight._rel(path),
                        "line": line_no,
                        "patterns": sorted(matches),
                        "text": line.strip(),
                    }
                )
    artifact_roots = [
        preflight.REPO_ROOT / ".polisyos",
        preflight.REPO_ROOT / "tests" / "fixtures",
        preflight.CHECKPOINT_FIXTURE_ROOT,
    ]
    artifacts: list[dict[str, Any]] = []
    for root in artifact_roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if path.suffix in {".pkl", ".pickle", ".joblib", ".ckpt"}:
                artifacts.append({"path": preflight._rel(path), "bytes": path.stat().st_size})
    return {
        "version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "call_sites": call_sites,
        "live_artifacts": artifacts,
        "canonical_fixture_root": preflight._rel(preflight.CHECKPOINT_FIXTURE_ROOT),
    }


def _base_names(base: ast.expr) -> set[str]:
    names: set[str] = set()
    try:
        rendered = ast.unparse(base)
    except Exception:
        rendered = ""
    if rendered:
        names.add(rendered)
        names.add(rendered.rsplit(".", 1)[-1])
    if isinstance(base, ast.Name):
        names.add(base.id)
    elif isinstance(base, ast.Attribute):
        names.add(base.attr)
    return names


def collect_pydantic_models(paths: Sequence[Path]) -> list[dict[str, Any]]:
    from tools.quality.validation import decomposition_preflight as preflight

    models: list[dict[str, Any]] = []
    for path in paths:
        tree = preflight._parse_python(path)
        if tree is None:
            continue
        module_fqn = preflight.module_fqn_from_path(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            base_names = (
                set().union(*(_base_names(base) for base in node.bases)) if node.bases else set()
            )
            if "BaseModel" in base_names:
                models.append(
                    {
                        "fqn": f"{module_fqn}.{node.name}",
                        "module": module_fqn,
                        "name": node.name,
                        "source_file": preflight._rel(path),
                        "line": node.lineno,
                    }
                )
    return sorted(models, key=lambda item: item["fqn"])


def collect_registration_audit(paths: Sequence[Path]) -> list[dict[str, Any]]:
    from tools.quality.validation import decomposition_preflight as preflight

    registrations: list[dict[str, Any]] = []
    for path in paths:
        for line_no, line in enumerate(preflight._read_text(path).splitlines(), start=1):
            matches = [pattern for pattern in preflight.REGISTRATION_PATTERNS if pattern in line]
            if matches:
                registrations.append(
                    {
                        "source_file": preflight._rel(path),
                        "line": line_no,
                        "patterns": sorted(matches),
                        "text": line.strip(),
                    }
                )
    return registrations


def collect_openapi_model_usage(models: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    from tools.quality.validation import decomposition_preflight as preflight

    schema_path = preflight.REPO_ROOT / "schemas" / "runtime_api_v1.openapi.json"
    if not schema_path.exists():
        return []
    schema_text = schema_path.read_text(encoding="utf-8")
    try:
        schema = json.loads(schema_text)
    except json.JSONDecodeError:
        schema = {}
    defs = set(schema.get("components", {}).get("schemas", {})) | set(schema.get("$defs", {}))
    usages: list[dict[str, Any]] = []
    for model in models:
        name = str(model["name"])
        fqn = str(model["fqn"])
        hits: list[str] = []
        if fqn in schema_text:
            hits.append("fqn")
        if name in defs:
            hits.append("schema_key")
        elif name in schema_text:
            hits.append("name")
        usages.append({"model_fqn": fqn, "schema_hits": hits})
    return usages


def collect_external_importers(
    move_map: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    from tools.quality.validation import decomposition_preflight as preflight

    source_fqns = [str(item["source_fqn"]) for item in move_map]
    importers: dict[str, list[dict[str, Any]]] = {fqn: [] for fqn in source_fqns}
    parent_leaf = {fqn: fqn.rsplit(".", 1) for fqn in source_fqns}
    for path in preflight._iter_text_files(*preflight.AUDIT_SCOPES):
        rel_path = preflight._rel(path)
        if rel_path == "tools/quality/validation/decomposition_preflight.py":
            continue
        text = preflight._read_text(path)
        for fqn in source_fqns:
            source_path = next(
                str(item["source_path"]) for item in move_map if str(item["source_fqn"]) == fqn
            )
            if rel_path == source_path:
                continue
            if fqn in text:
                lines = [
                    index for index, line in enumerate(text.splitlines(), start=1) if fqn in line
                ]
                for line_no in lines:
                    importers[fqn].append(
                        {"path": rel_path, "line": line_no, "kind": "literal_fqn"}
                    )
        if path.suffix != ".py":
            continue
        tree = preflight._parse_python(path)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                for fqn, (parent, leaf) in parent_leaf.items():
                    if node.module == parent and any(alias.name == leaf for alias in node.names):
                        importers[fqn].append(
                            {
                                "path": rel_path,
                                "line": node.lineno,
                                "kind": "from_parent_import_leaf",
                            }
                        )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in importers:
                        importers[alias.name].append(
                            {"path": rel_path, "line": node.lineno, "kind": "import_module"}
                        )
    for fqn in importers:
        seen: set[tuple[str, int, str]] = set()
        deduped: list[dict[str, Any]] = []
        for item in importers[fqn]:
            key = (str(item["path"]), int(item["line"]), str(item["kind"]))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        importers[fqn] = sorted(
            deduped, key=lambda item: (item["path"], item["line"], item["kind"])
        )
    return importers


def collect_public_surface_snapshot() -> dict[str, Any]:
    """Snapshot public definitions and statically resolved exported aliases."""
    from tools.quality.validation import decomposition_preflight as preflight

    return build_public_surface_snapshot(
        source_root=preflight.SRC_ROOT,
        parse_python=preflight._parse_python,
        module_fqn=preflight.module_fqn_from_path,
        relative_path=preflight._rel,
        base_names=_base_names,
        relative_import=_runtime_relative_import,
        literal_string=preflight._literal_string,
    )


def collect_schema_baseline() -> dict[str, Any]:
    from tools.quality.validation import decomposition_preflight as preflight

    paths = [preflight.REPO_ROOT / "schemas" / "runtime_api_v1.openapi.json"]
    schema_entries: list[dict[str, Any]] = []
    for path in paths:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = {}
        defs = sorted(
            set(payload.get("$defs", {})) | set(payload.get("components", {}).get("schemas", {}))
        )
        schema_entries.append(
            {
                "path": preflight._rel(path),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "defs_keys": defs,
            }
        )
    return {"version": 1, "generated_at": datetime.now(UTC).isoformat(), "schemas": schema_entries}


def measure_import_time(runs: int = 10) -> dict[str, Any]:
    from tools.quality.validation import decomposition_preflight as preflight

    packages = ("polisyos.scientist", "polisyos.foundry")
    env = os.environ.copy()
    env["PYTHONPATH"] = (
        f"{preflight.SRC_ROOT}{os.pathsep}{preflight.REPO_ROOT}{os.pathsep}{env.get('PYTHONPATH', '')}"
    )
    results: dict[str, Any] = {
        "version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "runs": runs,
    }
    for package in packages:
        samples_ms: list[float] = []
        cumulative_us: list[int] = []
        for _ in range(runs):
            started = preflight.time.perf_counter()
            completed = preflight.subprocess.run(
                [sys.executable, "-X", "importtime", "-c", f"import {package}"],
                cwd=preflight.REPO_ROOT,
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            elapsed_ms = (preflight.time.perf_counter() - started) * 1000.0
            if completed.returncode != 0:
                raise RuntimeError(f"{package}: import exited with code {completed.returncode}")
            cumulative = _parse_importtime_cumulative_us(completed.stderr, package)
            if cumulative is None:
                raise RuntimeError(f"{package}: exact importtime timing row missing")
            samples_ms.append(round(elapsed_ms, 3))
            cumulative_us.append(cumulative)
        sorted_samples = sorted(samples_ms)
        p95_index = min(len(sorted_samples) - 1, round((len(sorted_samples) - 1) * 0.95))
        results[package] = {
            "samples_wall_ms": samples_ms,
            "median_wall_ms": round(median(samples_ms), 3),
            "p95_wall_ms": sorted_samples[p95_index],
            "median_importtime_cumulative_us": int(median(cumulative_us)),
        }
    return results


def _parse_importtime_cumulative_us(stderr: str, package: str) -> int | None:
    for line in reversed(stderr.splitlines()):
        if not line.startswith("import time:"):
            continue
        parts = [part.strip() for part in line.removeprefix("import time:").split("|")]
        if (
            len(parts) == 3
            and parts[2] == package
            and parts[0].isdecimal()
            and parts[1].isdecimal()
        ):
            return int(parts[1])
    return None


def create_checkpoint_fixtures() -> list[dict[str, Any]]:
    from tools.quality.validation import decomposition_preflight as preflight

    if str(preflight.SRC_ROOT) not in sys.path:
        sys.path.insert(0, str(preflight.SRC_ROOT))
    if str(preflight.REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(preflight.REPO_ROOT))

    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.foundry.agent_sim.experiment import (
        ExperimentConfig,
        ExperimentResult,
        ExperimentTracker,
    )
    from polisyos.scientist.orchestration.engine.checkpoint import (
        create_checkpoint,
        load_checkpoint,
    )
    from polisyos.scientist.orchestration.engine.state import ExperimentState

    manifests: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="phase3a-checkpoint-compat-") as temp_dir_name:
        temp_dir = Path(temp_dir_name)

        foundry_config = ExperimentConfig(
            name="phase3a_agent_sim_canonical",
            description="Phase 3A canonical pickle compatibility fixture.",
            tags=["phase3a", "checkpoint_compat"],
            seed=143,
            created_at="2026-05-03T00:00:00+00:00",
        )
        foundry_result = ExperimentResult(
            config=foundry_config,
            metrics={"reward": 1.0, "loss": 0.125},
            final_state={"step": 2, "status": "ok"},
            model_path="model.eqx",
            duration_seconds=0.5,
        )
        tracker = ExperimentTracker(temp_dir / "foundry")
        with tracker.run(foundry_config) as run:
            run.log_metric("reward", 1.0)
            run.log_metric("loss", 0.125)
            run.log_artifact("agent_sim_experiment_result", foundry_result)
            produced_foundry_path = run.run_dir / "agent_sim_experiment_result.pkl"
            foundry_data = produced_foundry_path.read_bytes()

        scientist_store = FileSystemCAS(temp_dir / "scientist_cas")
        scientist_state = ExperimentState(
            run_id="phase3a_scientist_checkpoint",
            params={"status": "ok"},
        )
        created = create_checkpoint(
            scientist_store,
            run_id=scientist_state.run_id,
            state=scientist_state.model_dump(mode="python", by_alias=True, exclude_none=False),
            sequence_number=1,
            completed_node_alias="phase3a_node",
            completed_node_id="scientist.node_noop@1.0.0",
            completed_nodes=["phase3a_node"],
            workflow_id="phase3a_workflow",
            workflow_fingerprint="a" * 64,
            fsm_phase="completed",
            cache_entry_refs=[],
        )
        scientist_checkpoint = load_checkpoint(scientist_store, created.checkpoint_ref)
        scientist_data = pickle.dumps(scientist_checkpoint, protocol=4)

    fixtures: list[tuple[Path, bytes, dict[str, Any]]] = [
        (
            preflight.CHECKPOINT_FIXTURE_ROOT / "foundry" / "agent_sim_experiment_result.pkl",
            foundry_data,
            {
                "package": "foundry",
                "scenario": "agent_sim_experiment_result",
                "producer": "polisyos.foundry.agent_sim.experiment.ExperimentRun.log_artifact",
                "expected_type": "polisyos.foundry.agent_sim.experiment.ExperimentResult",
                "expected_fields": {
                    "config.name": "phase3a_agent_sim_canonical",
                    "metrics.reward": 1.0,
                },
            },
        ),
        (
            preflight.CHECKPOINT_FIXTURE_ROOT / "scientist" / "engine_checkpoint_artifact.pkl",
            scientist_data,
            {
                "package": "scientist",
                "scenario": "engine_checkpoint_artifact",
                "producer": "polisyos.scientist.orchestration.engine.checkpoint.create_checkpoint/load_checkpoint",
                "expected_type": "polisyos.scientist.orchestration.engine.checkpoint.CheckpointArtifact",
                "expected_fields": {
                    "metadata.run_id": "phase3a_scientist_checkpoint",
                    "state.params.status": "ok",
                },
            },
        ),
    ]

    for path, data, manifest in fixtures:
        atomic_write_bytes(path, data)
        manifest = {**manifest, "path": preflight._rel(path), "bytes": len(data)}
        atomic_write_json(path.with_suffix(".json"), manifest)
        manifests.append(manifest)
    return manifests


def _lookup_field(obj: Any, dotted: str) -> Any:
    value = obj
    for part in dotted.split("."):
        if isinstance(value, Mapping):
            value = value[part]
        else:
            value = getattr(value, part)
    return value


def validate_pickle_fixtures() -> list[preflight.Finding]:
    from tools.quality.validation import decomposition_preflight as preflight

    findings: list[preflight.Finding] = []
    for manifest_path in sorted(preflight.CHECKPOINT_FIXTURE_ROOT.glob("*/*.json")):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        fixture_path = preflight.REPO_ROOT / manifest["path"]
        try:
            with fixture_path.open("rb") as stream:
                obj = pickle.load(stream)  # noqa: S301 - committed compatibility fixture.
        except Exception as exc:
            findings.append(
                preflight.Finding(
                    "pickle_compat_gate", "fixture failed to load", f"{fixture_path}: {exc}"
                )
            )
            continue
        observed_type = f"{type(obj).__module__}.{type(obj).__qualname__}"
        if observed_type != manifest["expected_type"]:
            findings.append(
                preflight.Finding(
                    "pickle_compat_gate",
                    "fixture loaded as an unexpected type",
                    f"{fixture_path}: {observed_type}",
                )
            )
        for field, expected in manifest.get("expected_fields", {}).items():
            try:
                observed = _lookup_field(obj, field)
            except Exception as exc:
                findings.append(
                    preflight.Finding(
                        "pickle_compat_gate",
                        "fixture field missing",
                        f"{fixture_path}: {field}: {exc}",
                    )
                )
                continue
            if observed != expected:
                findings.append(
                    preflight.Finding(
                        "pickle_compat_gate",
                        "fixture field mismatch",
                        f"{fixture_path}: {field} expected {expected!r}, got {observed!r}",
                    )
                )
    return findings
