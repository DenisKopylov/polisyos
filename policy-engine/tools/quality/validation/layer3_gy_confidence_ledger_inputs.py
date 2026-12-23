"""Resolve N11 accounting inputs and revalidate the selected N13B passports."""

from __future__ import annotations

import hashlib
import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tools.quality.validation.metadata_lineage import metadata_lineage_path

if TYPE_CHECKING:
    from tools.quality.validation.substrate_source_context import CandidateSubstrateSourceContext


DEFAULT_N10_CAPSTONE = Path(
    "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json"
)
# N11 consumes the reviewed metadata lineage. The unversioned contract remains
# historical; a new registry selection requires its own accounting review.
_N13B_LINEAGE = 2
DEFAULT_N13B_CONTRACT = metadata_lineage_path(
    Path("architecture/policy_design_case/layer3_gy_n13b_acquisition_executor_contract.json"),
    _N13B_LINEAGE,
)
DEFAULT_N13B_REENTRY_TRACE = metadata_lineage_path(
    Path("architecture/policy_design_case/layer3_gy_n13b_reentry_trace.json"), _N13B_LINEAGE
)
DEFAULT_N13B_REGISTRY = Path(
    "architecture/policy_design_case/layer3_gy_n13b_acquisition_registry.json"
)
DEFAULT_N13B_JOURNAL = metadata_lineage_path(
    Path("architecture/policy_design_case/layer3_gy_acquisition_raw_journal.jsonl"), _N13B_LINEAGE
)
# Raw responses and passport payloads stay in the shared store. Only the
# acceptance case and its derived artifacts use the versioned store.
DEFAULT_N13B_CAS = Path("architecture/policy_design_case/layer3_gy_acquisition_cas")
_N13B_ACCEPTANCE_CAS = metadata_lineage_path(DEFAULT_N13B_CAS, _N13B_LINEAGE)
DEFAULT_GENERATED_ARTIFACTS = Path("architecture/generated_artifacts.toml")


class OwnerProjectionError(RuntimeError):
    """Fail-closed error raised when a projected owner cannot be recomputed."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code = code
        self.detail = detail or code
        super().__init__(f"{code}: {self.detail}")


@dataclass(frozen=True)
class N13bPassportOwnerProjection:
    """One admission passport after public resolve-bind-verify revalidation."""

    passport_id: str
    epoch_id: int
    variable_id: str
    source_lane: str
    observation_class: str
    authority_entry_id: str
    authority_provision_id: str
    authority_registry_content_sha256: str
    raw_evidence_event_sha256: str
    raw_artifact_id: str
    source_watermark: str
    status: str
    rejection_codes: tuple[str, ...]
    projection_sha256: str


def _n10_candidate_snapshot(
    repo_root: Path,
    *,
    candidate_path: Path,
    source_context: CandidateSubstrateSourceContext,
) -> tuple[Path, str]:
    """Resolve and hash one full N10 candidate under its selected source profile."""

    try:
        source_context.require_source_owner_root(repo_root)
        resolved = source_context.require_workspace_path(candidate_path)
        if not resolved.is_file():
            raise OwnerProjectionError("n10_candidate_artifact_unreadable")
        return resolved, _file_sha256(resolved)
    except OwnerProjectionError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise OwnerProjectionError(
            "n10_candidate_source_context_invalid", type(exc).__name__
        ) from exc


def _require_n13b_lineage(repo_root: Path) -> None:
    """Reject a different custody epoch before opening either accounting source."""
    from tools.quality.validation.evidence_journal_custody import (
        _n13b_commands_select_lineage,
        _n13b_lifecycle_families,
    )

    try:
        registered = tomllib.loads((repo_root / DEFAULT_GENERATED_ARTIFACTS).read_text("utf-8"))
        active, frozen = _n13b_lifecycle_families(registered)
        selected = _n13b_commands_select_lineage(active, _N13B_LINEAGE)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise OwnerProjectionError("n13b_lineage_registry_invalid", str(exc)) from exc
    if (
        not selected
        or DEFAULT_N13B_CONTRACT.as_posix() not in active["outputs"]
        or DEFAULT_N13B_REENTRY_TRACE.as_posix() not in frozen["outputs"]
        or DEFAULT_N13B_JOURNAL.as_posix() not in frozen["outputs"]
    ):
        raise OwnerProjectionError("n13b_lineage_selection_mismatch")


def _load_revalidated_passports(
    *,
    repo_root: Path,
    catalog_path: Path,
    l5_path: Path,
    overlay_state: Any,
    expected_response_admitted_count: int,
) -> tuple[N13bPassportOwnerProjection, ...]:
    overlay_path = _resolve_repo_ref(repo_root, str(overlay_state.overlay_ref))
    overlay_present = overlay_path.exists() or overlay_path.is_symlink()
    claimed_count = max(
        int(expected_response_admitted_count),
        int(overlay_state.epoch_count),
        int(overlay_state.admitted_observation_count),
    )
    if not overlay_state.exists:
        if overlay_present:
            raise OwnerProjectionError("n13b_overlay_presence_drift")
        if claimed_count:
            raise OwnerProjectionError("n13b_admission_passports_unenumerable")
        return ()
    if not overlay_path.is_file():
        raise OwnerProjectionError("n13b_overlay_unreadable")
    if _file_sha256(overlay_path) != overlay_state.content_sha256:
        raise OwnerProjectionError("n13b_overlay_content_drift")

    from polisyos.data_forge.read_api import catalog as catalog_read_api

    try:
        connection = catalog_read_api.open_catalog_read_session(
            catalog_path,
            overlay_path=overlay_path,
        )
        try:
            epoch_count = _strict_db_int(
                connection.execute("SELECT count(*) FROM acquisition_epochs").fetchone()[0],
                field="epoch_count",
            )
            registration_count = _strict_db_int(
                connection.execute("SELECT count(*) FROM acquisition_registrations").fetchone()[0],
                field="registration_count",
            )
            observation_count = _strict_db_int(
                connection.execute(
                    "SELECT count(*) FROM acquisition_overlay.ds_observations"
                ).fetchone()[0],
                field="observation_count",
            )
            rows = connection.execute(
                "SELECT passport_id, epoch_id, passport_content_sha256, passport_json "
                "FROM acquisition_passports ORDER BY passport_id"
            ).fetchall()
        finally:
            connection.close()
    except Exception as exc:  # noqa: BLE001 - fail-closed owner boundary
        raise OwnerProjectionError("n13b_overlay_owner_invalid", str(exc)) from exc

    if (
        epoch_count != overlay_state.epoch_count
        or registration_count != overlay_state.registration_count
        or observation_count != overlay_state.admitted_observation_count
    ):
        raise OwnerProjectionError("n13b_overlay_count_drift")
    if len(rows) != epoch_count or expected_response_admitted_count > len(rows):
        raise OwnerProjectionError("n13b_admission_passports_unenumerable")
    if not rows:
        return ()

    from polisyos.core import artifacts

    try:
        authority = catalog_read_api.CanonicalAcquisitionAuthority.from_provision(
            repo_root=repo_root,
            baseline_path=catalog_path,
            l5_measurement_registry_path=l5_path,
        )
        artifact_store = artifacts.FileSystemCAS.open_existing_read_only(
            Path(repo_root) / DEFAULT_N13B_CAS
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed owner boundary
        raise OwnerProjectionError("n13b_passport_owner_unresolved", str(exc)) from exc
    projections: list[N13bPassportOwnerProjection] = []
    for row_id, row_epoch, row_content_sha256, raw_json in rows:
        if (
            type(row_id) is not str
            or type(row_epoch) is not int
            or type(row_content_sha256) is not str
            or type(raw_json) is not str
        ):
            raise OwnerProjectionError("n13b_passport_row_wire_invalid")
        try:
            payload = json.loads(raw_json)
        except (TypeError, json.JSONDecodeError) as exc:
            raise OwnerProjectionError("n13b_passport_payload_invalid", row_id) from exc
        if not isinstance(payload, dict) or _content_sha256(payload) != row_content_sha256:
            raise OwnerProjectionError("n13b_passport_content_drift", row_id)
        try:
            passport = _revalidate_passport_payload(
                payload,
                artifact_store=artifact_store,
                authority=authority,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed owner boundary
            raise OwnerProjectionError(
                "n13b_passport_revalidation_failed",
                row_id,
            ) from exc
        if passport.passport_id != row_id or passport.epoch_id != row_epoch:
            raise OwnerProjectionError("n13b_passport_row_identity_drift", row_id)
        values = {
            "passport_id": passport.passport_id,
            "epoch_id": passport.epoch_id,
            "variable_id": passport.variable_id,
            "source_lane": passport.source_lane,
            "observation_class": _enum_value(passport.observation_class),
            "authority_entry_id": passport.authority_entry_id,
            "authority_provision_id": passport.authority_provision_id,
            "authority_registry_content_sha256": (passport.authority_registry_content_sha256),
            "raw_evidence_event_sha256": passport.raw_evidence_ref.event_sha256,
            "raw_artifact_id": passport.raw_artifact_id,
            "source_watermark": passport.source_watermark,
            "status": _enum_value(passport.status),
            "rejection_codes": passport.rejection_codes,
        }
        projections.append(
            N13bPassportOwnerProjection(
                **values,
                projection_sha256=_content_sha256(values),
            )
        )
    ordered = tuple(sorted(projections, key=lambda row: row.passport_id))
    if len({row.passport_id for row in ordered}) != len(ordered):
        raise OwnerProjectionError("n13b_passport_denominator_duplicate")
    return ordered


def _revalidate_passport_payload(
    payload: Mapping[str, Any],
    *,
    artifact_store: object,
    authority: object,
) -> Any:
    from polisyos.runtime.quality.acquisition_executor import (
        AdmissionPassport,
        revalidate_admission_passport,
    )

    passport = AdmissionPassport.model_validate(payload)
    return revalidate_admission_passport(
        passport,
        artifact_store=artifact_store,
        authority=authority,
    )


def _owner_cache_fence_records(
    repo_root: Path,
    *,
    catalog_path: Path,
    l5_path: Path,
    n10_candidate_path: Path | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> tuple[tuple[str, str], ...]:
    if (n10_candidate_path is None) != (source_context is None):
        raise OwnerProjectionError("n10_candidate_path_and_source_context_required_together")
    _require_n13b_lineage(repo_root)
    n13b_path = repo_root / DEFAULT_N13B_CONTRACT
    n13b_payload = _read_json_mapping(n13b_path, owner="n13b_contract_cache_fence")
    records: list[tuple[str, str]] = [
        ("catalog", _file_sha256(catalog_path)),
        ("l5", _file_sha256(l5_path)),
        (DEFAULT_N13B_CONTRACT.as_posix(), _file_sha256(n13b_path)),
    ]
    if n10_candidate_path is None:
        n10_path = repo_root / DEFAULT_N10_CAPSTONE
        n10_payload = _read_json_mapping(n10_path, owner="n10_capstone_cache_fence")
        records.insert(2, (DEFAULT_N10_CAPSTONE.as_posix(), _file_sha256(n10_path)))
        route_source_ref = DEFAULT_N10_CAPSTONE.as_posix()
    else:
        assert source_context is not None
        candidate_path, candidate_sha256 = _n10_candidate_snapshot(
            repo_root,
            candidate_path=n10_candidate_path,
            source_context=source_context,
        )
        n10_payload = _read_json_mapping(candidate_path, owner="n10_candidate_cache_fence")
        candidate_locator = {
            "candidate_sha256": candidate_sha256,
            "source_owner_manifest_ref": source_context.manifest_ref,
            "source_owner_manifest_sha256": source_context.manifest_sha256,
            "source_owner_use": source_context.source_use,
            "candidate_relative_path": candidate_path.relative_to(
                source_context.workspace_root
            ).as_posix(),
        }
        records.append(("n10_current_candidate", _content_sha256(candidate_locator)))
        route_source_ref = f"n10-candidate://sha256/{candidate_sha256.removeprefix('sha256:')}"
    records.extend(_n10_declared_source_fence(repo_root, n10_payload))
    try:
        from tools.quality.validation.layer3_gy_n13a_acquisition_census import (
            extract_route_projection,
        )

        route_projection = extract_route_projection(
            capstone=n10_payload,
            capstone_source=route_source_ref,
        )
        records.append(
            (
                "n10_route_projection",
                route_projection.projection_binding.projection_content_sha256,
            )
        )
    except Exception as exc:  # noqa: BLE001 - loader will emit the typed owner error
        records.append(("n10_route_projection", f"invalid:{type(exc).__name__}"))

    for key in (
        "authority_owner",
        "journal",
        "quarantine",
        "reentry",
        "world_growth",
        "capstone_routes",
    ):
        nested = n13b_payload.get(key)
        projection_hash = nested.get("projection_sha256") if isinstance(nested, dict) else None
        records.append((f"n13b_{key}_projection", str(projection_hash or "missing")))

    registry_path = repo_root / DEFAULT_N13B_REGISTRY
    registry_payload = _read_json_mapping(registry_path, owner="n13b_registry_cache_fence")
    records.extend(
        (
            ("n13b_registry_content", str(registry_payload.get("content_sha256") or "missing")),
            (DEFAULT_N13B_REGISTRY.as_posix(), _file_sha256(registry_path)),
        )
    )
    declared_paths: set[str] = {
        DEFAULT_N13B_JOURNAL.as_posix(),
        DEFAULT_N13B_REENTRY_TRACE.as_posix(),
        DEFAULT_GENERATED_ARTIFACTS.as_posix(),
    }
    for field in ("source_owners", "evidence_bindings"):
        raw_rows = n13b_payload.get(field)
        if not isinstance(raw_rows, list):
            records.append((f"n13b_{field}", "invalid"))
            continue
        for raw_row in raw_rows:
            if isinstance(raw_row, dict) and isinstance(raw_row.get("path"), str):
                declared_paths.add(str(raw_row["path"]))
            else:
                records.append((f"n13b_{field}_row", "invalid"))
    for relative in sorted(declared_paths):
        path = _resolve_relative_owner_path(repo_root, relative)
        records.append((relative, _file_sha256_or_missing(path)))
    for store in (DEFAULT_N13B_CAS, _N13B_ACCEPTANCE_CAS):
        records.extend(_directory_fence(repo_root / store, repo_root=repo_root))
    overlay_ref = _overlay_ref_from_reentry(repo_root)
    overlay_path = _resolve_repo_ref(repo_root, overlay_ref)
    records.append((overlay_ref, _file_sha256_or_missing(overlay_path)))
    return tuple(records)


def _owner_cache_fence(
    repo_root: Path,
    *,
    catalog_path: Path,
    l5_path: Path,
) -> str:
    """Return the legacy aggregate fence retained for diagnostic compatibility."""

    records = _owner_cache_fence_records(
        repo_root,
        catalog_path=catalog_path,
        l5_path=l5_path,
    )
    payload = json.dumps(records, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return f"sha256:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def _n10_declared_source_fence(
    repo_root: Path,
    n10_payload: Mapping[str, Any],
) -> tuple[tuple[str, str], ...]:
    """Hash every source reference declared by the N10 owner.

    The source vocabulary is data-derived: a newly declared owner path enters
    the fence without a checker-code change.  Literal content identities are
    retained as identities rather than misread as paths.
    """

    top_level = n10_payload.get("source_refs")
    stability = n10_payload.get("provenance_stability")
    nested = stability.get("source_refs") if isinstance(stability, dict) else None
    if not isinstance(top_level, dict) or not isinstance(nested, dict):
        raise OwnerProjectionError("n10_source_refs_missing")
    if top_level != nested:
        raise OwnerProjectionError("n10_source_refs_projection_drift")
    records: list[tuple[str, str]] = []
    for key, raw_ref in sorted(top_level.items()):
        if type(key) is not str or type(raw_ref) is not str:
            raise OwnerProjectionError("n10_source_ref_invalid")
        record_key = f"n10_source_ref:{key}"
        if raw_ref.startswith("sha256:"):
            if len(raw_ref) != 71 or any(char not in "0123456789abcdef" for char in raw_ref[7:]):
                raise OwnerProjectionError("n10_source_identity_invalid", key)
            records.append((record_key, raw_ref))
            continue
        path = (
            _resolve_repo_ref(repo_root, raw_ref)
            if raw_ref.startswith("repo://")
            else _resolve_relative_owner_path(repo_root, raw_ref)
        )
        records.append((record_key, _file_sha256(path)))
    return tuple(records)


def _strict_db_int(value: object, *, field: str) -> int:
    """Accept an exact database integer without bool/string coercion."""

    if type(value) is not int:
        raise OwnerProjectionError("n13b_overlay_row_wire_invalid", field)
    return value


def _overlay_ref_from_reentry(repo_root: Path) -> str:
    payload = _read_json_mapping(
        Path(repo_root) / DEFAULT_N13B_REENTRY_TRACE,
        owner="n13b_reentry_cache_fence",
    )
    state = payload.get("overlay_state")
    if not isinstance(state, dict) or not isinstance(state.get("overlay_ref"), str):
        raise OwnerProjectionError("n13b_overlay_ref_missing")
    return str(state["overlay_ref"])


def _directory_fence(directory: Path, *, repo_root: Path) -> tuple[tuple[str, str], ...]:
    if not directory.exists():
        return ((directory.relative_to(repo_root).as_posix(), "missing"),)
    if not directory.is_dir():
        raise OwnerProjectionError("n13b_cas_owner_invalid")
    # Opening CAS for readback can create empty coordination files. They carry
    # no evidence. Include any nonempty, linked or out-of-layout names.
    transaction_root = directory / "artifacts/ownership/transactions"
    empty_locks = {transaction_root / "root.lock"}
    empty_locks.update(
        transaction_root / "locks" / f"stripe-{stripe:02d}.lock" for stripe in range(64)
    )
    rows: list[tuple[str, str]] = []
    for path in sorted(item for item in directory.rglob("*") if item.is_file()):
        if path in empty_locks and path.resolve() == path:
            details = path.stat()
            if details.st_size == 0 and details.st_nlink == 1:
                continue
        rows.append((path.relative_to(repo_root).as_posix(), _file_sha256(path)))
    return tuple(rows)


def _resolve_repo_ref(repo_root: Path, ref: str) -> Path:
    prefix = "repo://"
    if not ref.startswith(prefix):
        raise OwnerProjectionError("owner_repo_ref_invalid", ref)
    return _resolve_relative_owner_path(repo_root, ref.removeprefix(prefix))


def _resolve_relative_owner_path(repo_root: Path, relative: str) -> Path:
    path = Path(relative)
    if path.is_absolute():
        raise OwnerProjectionError("owner_path_outside_repo", relative)
    root = Path(repo_root).resolve()
    candidate = (root / path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise OwnerProjectionError("owner_path_outside_repo", relative) from exc
    return candidate


def _read_json_mapping(path: Path, *, owner: str) -> dict[str, Any]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OwnerProjectionError(f"{owner}_unreadable", str(exc)) from exc
    if not isinstance(payload, dict):
        raise OwnerProjectionError(f"{owner}_mapping_required")
    return payload


def _content_sha256(value: object) -> str:
    from polisyos.fabric.data_plane import content_sha256

    return content_sha256(value)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise OwnerProjectionError("owner_file_unreadable", str(path)) from exc
    return f"sha256:{digest.hexdigest()}"


def _file_sha256_or_missing(path: Path) -> str:
    if not path.is_file():
        return "missing"
    return _file_sha256(path)


def _enum_value(value: object) -> str:
    return str(getattr(value, "value", value))
